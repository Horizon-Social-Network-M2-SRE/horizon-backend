"""users module: the caller's own account and other users' public profiles."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from pymongo.asynchronous.database import AsyncDatabase
from redis.asyncio import Redis

from app.auth.deps import CurrentUser
from app.core.db import get_db
from app.core.redis import get_redis
from app.users.profiles import FieldNotForUserType, ProfileNotFound, load_me, load_public, update_profile
from app.users.schemas import ErrorResponse, ObjectIdStr, ProfileUpdate, UserMe, UserPublic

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
        status.HTTP_422_UNPROCESSABLE_CONTENT: {
            "description": "Invalid field, email or userType sent, or the type-specific field of another type"
        },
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
