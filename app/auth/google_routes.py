"""Sign in and sign up with a Horizon Google account (see app/auth/google.py for the checks).

Browser flow:
1. ``GET /auth/google/start``: redirect to Google, with ``state`` in a short-lived cookie.
2. ``GET /auth/google/callback``: Google sends the browser back. An existing account (same
   Google account, or same email, then linked) is signed in and sent to ``/feed``; a new person
   is sent to ``/register/google`` with a pending sign-up kept 15 minutes.
3. ``GET``/``POST /auth/google/signup``: the profile step reads what Google said, then creates
   the account with the chosen role and signs in.
Every refusal goes back to ``/login?error=google_<reason>``, which the web app explains.
"""

import json
import logging
import secrets
from dataclasses import asdict
from typing import Annotated, Any

from bson import ObjectId
from fastapi import APIRouter, Body, Depends, HTTPException, Request, Response, status
from fastapi.responses import RedirectResponse
from pymongo.asynchronous.database import AsyncDatabase
from pymongo.errors import DuplicateKeyError
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.auth.deps import REDIS_UNAVAILABLE
from app.auth.google import GoogleAuthError, GoogleDomainError, GoogleIdentity, GoogleOAuth, Pkce
from app.auth.metrics import GOOGLE_SIGNINS
from app.auth.router import TokenResponse, _auth_rate_limit, _token_response
from app.auth.schemas import GoogleSignupPending, GoogleSignupRequest, GoogleStatus
from app.auth.tokens import issue_tokens, revoke_user_sessions
from app.core.config import Settings
from app.core.db import get_db
from app.core.ratelimit import RATE_LIMITED, by_client_ip, enforce
from app.core.redis import REDIS_OUTAGE_ERRORS, get_redis
from app.models.profile import parse_profile
from app.users.profiles import cache_key
from app.users.schemas import ErrorResponse
from app.users.store import USERS, ensure_user_indexes, new_user_document

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/auth/google", tags=["auth"])

STATE_PREFIX = "auth:google:state:"
SIGNUP_PREFIX = "auth:google:signup:"
STATE_COOKIE = "google_state"
SIGNUP_COOKIE = "google_signup"
STATE_TTL_SECONDS = 10 * 60
SIGNUP_TTL_SECONDS = 15 * 60
# Set once the Google picture was offered as avatarUrl (#43): it is never offered again, so an
# avatar the owner removed does not come back at their next Google sign-in.
PICTURE_OFFERED = "googlePictureOffered"
# Set while the sessions opened with a removed password may not all be ended yet (see _link_by_email).
REVOKE_PENDING = "sessionsRevokePending"


def get_google(request: Request) -> GoogleOAuth | None:
    """The configured Google client, or None when GOOGLE_CLIENT_ID/SECRET are not set."""
    return request.app.state.google


def _cookie_path(settings: Settings) -> str:
    # Same prefix the browser sees as the refresh cookie (/api/auth behind the gateway).
    return f"{settings.refresh_cookie_path.rstrip('/')}/google"


def _set_cookie(response: Response, name: str, value: str, max_age: int, settings: Settings) -> None:
    # Lax, not Strict: the callback is a top-level navigation coming from accounts.google.com.
    response.set_cookie(
        name,
        value,
        max_age=max_age,
        path=_cookie_path(settings),
        secure=settings.refresh_cookie_secure,
        httponly=True,
        samesite="lax",
    )


def _clear_cookie(response: Response, name: str, settings: Settings) -> None:
    response.delete_cookie(
        name, path=_cookie_path(settings), secure=settings.refresh_cookie_secure, httponly=True, samesite="lax"
    )


def _redis_down(step: str, exc: Exception, settings: Settings) -> RedirectResponse:
    """/start and /callback are browser navigations, not API calls: a JSON 503 would be a blank
    error page. Back to sign-in instead, with the "try again" reason. Nothing was signed in."""
    GOOGLE_SIGNINS.labels("failure").inc()
    logger.warning("google %s: Redis unavailable, back to sign-in: %r", step, exc)
    return _back_to_login("failed", settings)


def _back_to_login(reason: str, settings: Settings) -> RedirectResponse:
    response = RedirectResponse(f"/login?error=google_{reason}", status_code=status.HTTP_303_SEE_OTHER)
    _clear_cookie(response, STATE_COOKIE, settings)
    return response


@router.get("", response_model=GoogleStatus)
async def google_status(google: Annotated[GoogleOAuth | None, Depends(get_google)]) -> GoogleStatus:
    """Whether Sign in with Google is configured, so the web app shows the button only then."""
    return GoogleStatus(enabled=google is not None)


@router.get("/start", response_class=RedirectResponse, status_code=status.HTTP_302_FOUND)
async def google_start(
    request: Request,
    redis: Annotated[Redis, Depends(get_redis)],
    google: Annotated[GoogleOAuth | None, Depends(get_google)],
) -> Response:
    """Send the browser to Google. Without a configured Google client, back to sign-in."""
    settings: Settings = request.app.state.settings
    if google is None:
        return _back_to_login("unavailable", settings)
    state, nonce, pkce = secrets.token_urlsafe(32), secrets.token_urlsafe(32), Pkce.new()
    try:
        # Its own budget, not the one of register and login: many people behind one address may sign
        # in with Google. It covers /callback too, which calls Google only with a state stored here.
        await enforce(
            redis,
            "google",
            by_client_ip(request),
            settings.rate_limit_window_seconds,
            settings.rate_limit_google_per_window,
        )
        await redis.set(
            STATE_PREFIX + state, json.dumps({"verifier": pkce.verifier, "nonce": nonce}), ex=STATE_TTL_SECONDS
        )
    except HTTPException:  # over the limit: a browser navigation, so no JSON 429 (see _redis_down)
        return _back_to_login("failed", settings)
    except REDIS_OUTAGE_ERRORS as exc:
        return _redis_down("start", exc, settings)
    response = RedirectResponse(
        google.authorization_url(state, nonce, pkce.challenge), status_code=status.HTTP_302_FOUND
    )
    _set_cookie(response, STATE_COOKIE, state, STATE_TTL_SECONDS, settings)
    return response


@router.get("/callback", response_class=RedirectResponse, status_code=status.HTTP_303_SEE_OTHER)
async def google_callback(
    request: Request,
    db: Annotated[AsyncDatabase, Depends(get_db)],
    redis: Annotated[Redis, Depends(get_redis)],
    google: Annotated[GoogleOAuth | None, Depends(get_google)],
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
) -> Response:
    """Google sends the browser back here: sign in, or start the profile step for a new person."""
    try:
        return await _callback(request, db, redis, google, code, state, error)
    except REDIS_OUTAGE_ERRORS as exc:
        return _redis_down("callback", exc, request.app.state.settings)


async def _callback(
    request: Request,
    db: AsyncDatabase,
    redis: Redis,
    google: GoogleOAuth | None,
    code: str | None,
    state: str | None,
    error: str | None,
) -> Response:
    settings: Settings = request.app.state.settings
    if google is None:
        return _back_to_login("unavailable", settings)
    # The state is single-use (GETDEL) and must match this browser's cookie: no forged callback.
    flow = await redis.getdel(STATE_PREFIX + state) if state and len(state) <= 128 else None
    cookie_state = request.cookies.get(STATE_COOKIE, "")
    if error or not code:
        GOOGLE_SIGNINS.labels("cancelled").inc()
        return _back_to_login("cancelled", settings)
    if not flow or not state or not secrets.compare_digest(cookie_state.encode(), state.encode()):
        GOOGLE_SIGNINS.labels("failure").inc()
        return _back_to_login("failed", settings)

    stored = json.loads(flow)
    try:
        id_token = await google.exchange_code(code, stored["verifier"])
        identity = await google.verify_id_token(id_token, stored["nonce"])
    except GoogleDomainError as exc:
        GOOGLE_SIGNINS.labels("refused").inc()
        logger.info("google sign-in refused: %s", exc)
        return _back_to_login("domain", settings)
    except GoogleAuthError as exc:
        GOOGLE_SIGNINS.labels("failure").inc()
        logger.warning("google sign-in failed: %s", exc)
        return _back_to_login("failed", settings)

    user = await db[USERS].find_one({"googleSub": identity.sub}, {"_id": 1, REVOKE_PENDING: 1})
    if user is not None and user.get(REVOKE_PENDING):
        # An earlier link removed the password but could not end every old session: finish it
        # before signing the owner in (a Redis error here sends them back to sign in, still pending).
        ended = await _end_old_sessions(db, redis, user["_id"])
        logger.info("google account link finished: %d session(s) ended", ended)
    if user is None:
        user = await db[USERS].find_one({"email": identity.email}, {"_id": 1, "googleSub": 1})
        if user is not None:
            if user.get("googleSub") not in (None, identity.sub):
                GOOGLE_SIGNINS.labels("failure").inc()
                return _back_to_login("failed", settings)
            await _link_by_email(db, redis, user["_id"], identity.sub)

    if user is not None:
        if identity.picture:
            await _offer_picture(db, redis, user["_id"], identity.picture)
        pair = await issue_tokens(redis, str(user["_id"]), settings)
        response = RedirectResponse("/feed", status_code=status.HTTP_303_SEE_OTHER)
        _token_response(response, pair, settings)
        _clear_cookie(response, STATE_COOKIE, settings)
        GOOGLE_SIGNINS.labels("success").inc()
        return response

    token = secrets.token_urlsafe(32)
    await redis.set(SIGNUP_PREFIX + token, json.dumps(asdict(identity)), ex=SIGNUP_TTL_SECONDS)
    response = RedirectResponse("/register/google", status_code=status.HTTP_303_SEE_OTHER)
    _set_cookie(response, SIGNUP_COOKIE, token, SIGNUP_TTL_SECONDS, settings)
    _clear_cookie(response, STATE_COOKIE, settings)
    GOOGLE_SIGNINS.labels("signup").inc()
    return response


async def _link_by_email(db: AsyncDatabase, redis: Redis, user_id: ObjectId, sub: str) -> None:
    """Same email, now proven by Google: the Google account owns it from here on.

    Register does not verify emails, so whoever set a password on this address may not be its
    owner: the password is removed and every session opened with it is ended. Ending sessions
    takes many Redis calls, any of which can fail, so the password is never removed while an old
    session may outlive it:
    1. end the sessions first; a Redis error stops here, with the account unchanged;
    2. remove the password, set ``googleSub`` and the ``sessionsRevokePending`` flag in one update;
    3. end the sessions again (a password login or refresh may have slipped in between), then
       clear the flag. If this fails, the flag stays and the next Google sign-in finishes it.
    """
    await revoke_user_sessions(redis, str(user_id))
    await db[USERS].update_one(
        {"_id": user_id},
        {"$set": {"googleSub": sub, REVOKE_PENDING: True}, "$unset": {"passwordHash": ""}},
    )
    ended = await _end_old_sessions(db, redis, user_id)
    logger.info("google account linked by email: password removed, %d session(s) ended", ended)


async def _end_old_sessions(db: AsyncDatabase, redis: Redis, user_id: ObjectId) -> int:
    """End every session of the account, then clear ``sessionsRevokePending``."""
    ended = await revoke_user_sessions(redis, str(user_id))
    await db[USERS].update_one({"_id": user_id}, {"$unset": {REVOKE_PENDING: ""}})
    return ended


async def _offer_picture(db: AsyncDatabase, redis: Redis, user_id: ObjectId, picture: str) -> None:
    """An account made before #43 (or a linked password account): the Google picture becomes its
    avatarUrl if it has none. Done at most once per account, see PICTURE_OFFERED."""
    result = await db[USERS].update_one(
        {"_id": user_id, PICTURE_OFFERED: {"$exists": False}},
        # $literal: the link is data, never read as a field path or an operator.
        [{"$set": {"avatarUrl": {"$ifNull": ["$avatarUrl", {"$literal": picture}]}, PICTURE_OFFERED: True}}],
    )
    if result.modified_count:
        try:
            await redis.delete(cache_key(str(user_id)))
        except RedisError as exc:
            # The picture is saved; a cached profile without it expires within its TTL.
            logger.warning("profile cache invalidation failed after the google picture: %r", exc)


async def _pending(request: Request, redis: Redis) -> GoogleIdentity | None:
    token = request.cookies.get(SIGNUP_COOKIE)
    raw = await redis.get(SIGNUP_PREFIX + token) if token and len(token) <= 128 else None
    return GoogleIdentity(**json.loads(raw)) if raw else None


_NO_PENDING: dict[int | str, dict[str, Any]] = {
    status.HTTP_404_NOT_FOUND: {"model": ErrorResponse, "description": "No Google sign-up in progress (expired)"},
    **REDIS_UNAVAILABLE,
}


@router.get("/signup", response_model=GoogleSignupPending, responses=_NO_PENDING)
async def google_signup_pending(request: Request, redis: Annotated[Redis, Depends(get_redis)]) -> GoogleSignupPending:
    """What Google said about the person on the profile step: email and name."""
    identity = await _pending(request, redis)
    if identity is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No Google sign-up in progress")
    return GoogleSignupPending(email=identity.email, first_name=identity.first_name, last_name=identity.last_name)


@router.post(
    "/signup",
    response_model=TokenResponse,
    status_code=status.HTTP_201_CREATED,
    responses={
        **_NO_PENDING,
        status.HTTP_409_CONFLICT: {"model": ErrorResponse, "description": "Email already registered"},
        **RATE_LIMITED,
    },
    dependencies=[Depends(_auth_rate_limit)],  # creates an account: same budget as register and login
)
async def google_signup(
    request: Request,
    response: Response,
    body: Annotated[GoogleSignupRequest, Body()],
    db: Annotated[AsyncDatabase, Depends(get_db)],
    redis: Annotated[Redis, Depends(get_redis)],
) -> TokenResponse:
    """Create the account from the Google identity plus the chosen role, then sign in."""
    settings: Settings = request.app.state.settings
    identity = await _pending(request, redis)
    if identity is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No Google sign-up in progress")
    if not request.app.state.user_indexes_ready:
        await ensure_user_indexes(db)
        request.app.state.user_indexes_ready = True

    # The email always comes from Google, never from the request body.
    profile = parse_profile({**body.model_dump(by_alias=True), "email": identity.email})
    doc = new_user_document(profile, password_hash=None, google_sub=identity.sub)
    if identity.picture:
        doc["avatarUrl"] = identity.picture  # the profile step has no avatar field
        doc[PICTURE_OFFERED] = True
    try:
        result = await db[USERS].insert_one(doc)
    except DuplicateKeyError:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Email already registered") from None
    await redis.delete(SIGNUP_PREFIX + (request.cookies.get(SIGNUP_COOKIE) or ""))

    pair = await issue_tokens(redis, str(result.inserted_id), settings)
    _clear_cookie(response, SIGNUP_COOKIE, settings)
    return _token_response(response, pair, settings)
