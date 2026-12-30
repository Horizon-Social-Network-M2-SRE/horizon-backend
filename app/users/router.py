"""users module: the caller's own account, other users' public profiles, and user search."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pymongo.asynchronous.database import AsyncDatabase
from redis.asyncio import Redis

from app.auth.deps import CurrentUser
from app.core.db import get_db
from app.core.redis import get_redis
from app.core.responses import validation_error
from app.models.profile import UserType
from app.users.metrics import SEARCHES
from app.users.profiles import FieldNotForUserType, ProfileNotFound, load_me, load_public, update_profile
from app.users.schemas import ErrorResponse, ObjectIdStr, ProfileUpdate, SearchPage, Suggestions, UserMe, UserPublic
from app.users.search import CURSOR_MAX_LENGTH, InvalidCursor, search_users
from app.users.store import normalize_name
from app.users.suggestions import suggest_people

router = APIRouter(
    prefix="/users",
    tags=["users"],
    responses={
        status.HTTP_401_UNAUTHORIZED: {"model": ErrorResponse, "description": "Missing or invalid token"},
        status.HTTP_503_SERVICE_UNAVAILABLE: {
            "model": ErrorResponse,
            "description": "Sessions store (Redis) unavailable: retry after the Retry-After delay",
        },
    },
)

Db = Annotated[AsyncDatabase, Depends(get_db)]
Cache = Annotated[Redis, Depends(get_redis)]

_NO_ACCOUNT = {status.HTTP_404_NOT_FOUND: {"model": ErrorResponse, "description": "The account no longer exists"}}


def _not_found() -> HTTPException:
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")


def _invalid_query(field: str, message: str) -> HTTPException:
    """Same shape as FastAPI's own 422, so the client reads every validation error the same way."""
    return HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        detail=[{"type": "value_error", "loc": ["query", field], "msg": message}],
    )


@router.get(
    "",
    response_model=SearchPage,
    responses={
        status.HTTP_422_UNPROCESSABLE_CONTENT: validation_error(
            "q missing, empty (also once spaces, hyphens and apostrophes are removed) or over "
            "50 characters; unknown type; limit outside 1..50; cursor not from a previous page"
        )
    },
)
async def search(
    claims: CurrentUser,
    db: Db,
    q: Annotated[
        str,
        Query(
            min_length=1,
            max_length=50,
            description="Name or start of a word of the name, case and accent insensitive",
            examples=["ben al"],
        ),
    ],
    user_type: Annotated[UserType | None, Query(alias="type", description="Only this user type")] = None,
    limit: Annotated[int, Query(ge=1, le=50, description="Results per page")] = 20,
    cursor: Annotated[
        str | None, Query(max_length=CURSOR_MAX_LENGTH, description="nextCursor of the previous page, for the next one")
    ] = None,
) -> SearchPage:
    """Search users by name, optionally by type, one page at a time (sorted by name).

    A word start matches: `sa`, `ben` and `ben al` all find *Sara Ben-Ali*. The caller is never
    in the results, and an empty result is a 200 with no items. Each result says how the caller is
    linked with that person (`connection`)."""
    text = normalize_name(q)
    if not text:
        raise _invalid_query("q", "q must contain something other than spaces, hyphens and apostrophes")
    try:
        page = await search_users(db, claims.user_id, text, user_type, limit, cursor)
    except InvalidCursor:
        raise _invalid_query("cursor", "cursor is not valid, start again without it")
    if cursor is None:  # counted once per search, not once per page
        SEARCHES.labels("results" if page.items else "empty").inc()
    return page


# Declared before /{user_id}, which would take "suggestions" for an id.
@router.get(
    "/suggestions",
    response_model=Suggestions,
    responses={status.HTTP_422_UNPROCESSABLE_CONTENT: validation_error("limit outside 1..20")},
)
async def suggestions(
    claims: CurrentUser,
    db: Db,
    limit: Annotated[int, Query(ge=1, le=20, description="How many people at most")] = 5,
) -> Suggestions:
    """People the caller may want to connect with, best first.

    First the people connected with the caller's connections (the most shared connections first),
    then those of the same type with the same major, speciality or role, then the newest accounts.
    Never the caller, nor anyone they already have a link with, even a rejected one: `connection` is
    always `none`. An empty list is a 200."""
    return await suggest_people(db, claims.user_id, limit)


@router.get("/me", response_model=UserMe, responses=_NO_ACCOUNT)
async def read_me(claims: CurrentUser, db: Db, redis: Cache) -> UserMe:
    """The signed-in user's account, with the email."""
    try:
        return await load_me(db, redis, claims.user_id)
    except ProfileNotFound:
        raise _not_found()


@router.patch(
    "/me",
    response_model=UserMe,
    responses={
        **_NO_ACCOUNT,
        status.HTTP_422_UNPROCESSABLE_CONTENT: validation_error(
            "Invalid field, email or userType sent, or the type-specific field of another type"
        ),
    },
)
async def update_me(update: ProfileUpdate, claims: CurrentUser, db: Db, redis: Cache) -> UserMe:
    """Edit the signed-in user's profile. Only the fields sent change; returns the updated account."""
    try:
        return await update_profile(db, redis, claims.user_id, update)
    except ProfileNotFound:
        raise _not_found()
    except FieldNotForUserType as exc:
        # Same shape as FastAPI's own 422, so the web form shows it next to the field.
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=[{"type": "value_error", "loc": ["body", exc.field], "msg": str(exc)}],
        )


@router.get(
    "/{user_id}",
    response_model=UserPublic,
    responses={status.HTTP_404_NOT_FOUND: {"model": ErrorResponse, "description": "No user with this id"}},
)
async def read_user(user_id: ObjectIdStr, claims: CurrentUser, db: Db, redis: Cache) -> UserPublic:
    """Another user's public profile (no email)."""
    try:
        return await load_public(db, redis, user_id)
    except ProfileNotFound:
        raise _not_found()
