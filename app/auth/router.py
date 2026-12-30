from contextlib import suppress
from typing import Annotated

from fastapi import APIRouter, Body, Depends, HTTPException, Request, Response, status
from fastapi.concurrency import run_in_threadpool
from fastapi.security import OAuth2PasswordRequestForm
from pydantic import BaseModel, Field, TypeAdapter
from pymongo.asynchronous.database import AsyncDatabase
from pymongo.errors import DuplicateKeyError
from redis.asyncio import Redis

from app.auth.deps import REDIS_UNAVAILABLE, CurrentUser, optional_bearer_token
from app.auth.metrics import LOGINS, REFRESHES, REGISTRATIONS
from app.auth.schemas import RegisterRequest
from app.auth.security import hash_password, verify_password
from app.auth.tokens import (
    InvalidTokenError,
    TokenPair,
    consume_refresh_token,
    decode_access_token,
    deny_access_token,
    issue_tokens,
    revoke_session,
    rotate_tokens,
    session_of_refresh_token,
)
from app.core.config import Settings
from app.core.db import get_db
from app.core.ratelimit import RATE_LIMITED, rate_limited
from app.core.redis import get_redis
from app.users.schemas import ErrorResponse, UserMe
from app.users.store import USERS, ensure_user_indexes, new_user_document

router = APIRouter(prefix="/auth", tags=["auth"])

_USER_ME: TypeAdapter[UserMe] = TypeAdapter(UserMe)

# Register, login and the Google sign-up (google_routes.py) share one budget per client IP (S3-10):
# none has a signed-in user yet to key on, and they are the endpoints credential-stuffing and
# signup spam would hit.
_auth_rate_limit = rate_limited("auth", "rate_limit_auth_per_window")


class TokenResponse(BaseModel):
    """The refresh token is never in the body: it travels only in an httpOnly cookie."""

    access_token: str
    token_type: str = "bearer"
    expires_in: int = Field(description="Access token lifetime in seconds")


def _token_response(response: Response, pair: TokenPair, settings: Settings) -> TokenResponse:
    response.set_cookie(
        settings.refresh_cookie_name,
        pair.refresh_token,
        max_age=settings.refresh_token_ttl_seconds,
        path=settings.refresh_cookie_path,
        secure=settings.refresh_cookie_secure,
        httponly=True,
        samesite="strict",
    )
    # Token responses must never be cached by a browser or proxy (RFC 6749, section 5.1).
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    return TokenResponse(access_token=pair.access_token, expires_in=pair.expires_in)


def _clear_refresh_cookie(response: Response, settings: Settings) -> None:
    response.delete_cookie(
        settings.refresh_cookie_name,
        path=settings.refresh_cookie_path,
        secure=settings.refresh_cookie_secure,
        httponly=True,
        samesite="strict",
    )


class Me(BaseModel):
    id: str


@router.post(
    "/register",
    status_code=status.HTTP_201_CREATED,
    response_model=UserMe,
    responses={
        status.HTTP_409_CONFLICT: {"model": ErrorResponse, "description": "Email already registered"},
        **REDIS_UNAVAILABLE,
        **RATE_LIMITED,
    },
    dependencies=[Depends(_auth_rate_limit)],
)
async def register(
    request: Request,
    body: Annotated[RegisterRequest, Body()],
    db: Annotated[AsyncDatabase, Depends(get_db)],
) -> UserMe:
    """Create an account. The email is stored lowercase and must be unique.

    Does not sign in: the web app calls ``/auth/login`` next.
    """
    if not request.app.state.user_indexes_ready:
        await ensure_user_indexes(db)  # fallback when MongoDB was not up at startup
        request.app.state.user_indexes_ready = True

    password_hash = await run_in_threadpool(hash_password, body.password)
    doc = new_user_document(body, password_hash)
    try:
        result = await db[USERS].insert_one(doc)
    except DuplicateKeyError:
        REGISTRATIONS.labels(result="duplicate").inc()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Email already registered") from None
    REGISTRATIONS.labels(result="success").inc()
    return _USER_ME.validate_python({**doc, "id": str(result.inserted_id)})


@router.post(
    "/login",
    response_model=TokenResponse,
    responses={
        status.HTTP_401_UNAUTHORIZED: {"model": ErrorResponse, "description": "Incorrect email or password"},
        **REDIS_UNAVAILABLE,
        **RATE_LIMITED,
    },
    dependencies=[Depends(_auth_rate_limit)],
)
async def login(
    request: Request,
    response: Response,
    form: Annotated[OAuth2PasswordRequestForm, Depends()],
    db: Annotated[AsyncDatabase, Depends(get_db)],
    redis: Annotated[Redis, Depends(get_redis)],
) -> TokenResponse:
    """OAuth2 password flow (``username`` is the email). Sets the refresh token cookie."""
    user = await db[USERS].find_one({"email": form.username.strip().lower()}, {"passwordHash": 1})
    # argon2 is CPU-bound (~50-100 ms): run it in the thread pool so other requests,
    # including health checks, keep being served during a burst of logins.
    password_hash = user.get("passwordHash") if user else None
    if not await run_in_threadpool(verify_password, form.password, password_hash):
        LOGINS.labels("failure").inc()
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect email or password",
            headers={"WWW-Authenticate": "Bearer"},
        )
    settings = request.app.state.settings
    pair = await issue_tokens(redis, str(user["_id"]), settings)
    LOGINS.labels("success").inc()
    return _token_response(response, pair, settings)


@router.post(
    "/refresh",
    response_model=TokenResponse,
    responses={
        status.HTTP_401_UNAUTHORIZED: {
            "model": ErrorResponse,
            "description": "Refresh cookie missing, unknown, already used or expired: sign in again",
        },
        **REDIS_UNAVAILABLE,
    },
)
async def refresh(
    request: Request,
    response: Response,
    redis: Annotated[Redis, Depends(get_redis)],
) -> TokenResponse:
    """Exchange the refresh token cookie for a new access token and a new cookie (rotation)."""
    settings = request.app.state.settings
    token = request.cookies.get(settings.refresh_cookie_name)
    grant = await consume_refresh_token(redis, token) if token and len(token) <= 256 else None
    pair = await rotate_tokens(redis, grant, settings) if grant else None
    if pair is None:
        REFRESHES.labels("failure").inc()
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid refresh token")
    REFRESHES.labels("success").inc()
    return _token_response(response, pair, settings)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT, responses=REDIS_UNAVAILABLE)
async def logout(
    request: Request,
    token: Annotated[str | None, Depends(optional_bearer_token)],
    redis: Annotated[Redis, Depends(get_redis)],
) -> Response:
    """End the session: its refresh token stops working and its access tokens are refused.

    The session is found from the access token, or, only when that is missing or no longer
    valid, from the refresh token cookie (a user coming back after 15 minutes can still sign out).
    Clears the cookie and answers 204, so signing out twice is harmless: never a 401.

    If Redis is down the session cannot be ended: 503 with Retry-After, and the cookie is kept,
    so the retry can still find and end the session. A 204 would tell the user they are signed
    out while their refresh token works again as soon as Redis is back.
    """
    settings = request.app.state.settings
    claims = None
    if token:
        with suppress(InvalidTokenError):  # expired or invalid: fall back to the cookie
            claims = decode_access_token(token, settings)
    if claims is not None:
        await revoke_session(redis, claims.session_id)
        await deny_access_token(redis, claims)
    else:
        cookie = request.cookies.get(settings.refresh_cookie_name)
        session_id = await session_of_refresh_token(redis, cookie) if cookie and len(cookie) <= 256 else None
        if session_id:
            await revoke_session(redis, session_id)
    response = Response(status_code=status.HTTP_204_NO_CONTENT)
    _clear_refresh_cookie(response, settings)
    return response


@router.get(
    "/me",
    response_model=Me,
    responses={
        status.HTTP_401_UNAUTHORIZED: {"model": ErrorResponse, "description": "Missing or invalid token"},
        **REDIS_UNAVAILABLE,
    },
)
async def me(claims: CurrentUser) -> Me:
    """The id of the signed-in account. 401 when the access token is missing, invalid, expired
    or signed out; 503 when the session cannot be checked (Redis down)."""
    return Me(id=claims.user_id)
