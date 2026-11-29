"""users module: the caller's own account and other users' public profiles."""

from fastapi import APIRouter, HTTPException, status

from app.auth.deps import CurrentUser
from app.users.schemas import ErrorResponse, ObjectIdStr, UserMe, UserPublic

router = APIRouter(
    prefix="/users",
    tags=["users"],
    responses={status.HTTP_401_UNAUTHORIZED: {"model": ErrorResponse, "description": "Missing or invalid token"}},
)


def _not_implemented() -> HTTPException:
    return HTTPException(status_code=status.HTTP_501_NOT_IMPLEMENTED, detail="Not implemented yet")


@router.get("/me", response_model=UserMe)
async def read_me(claims: CurrentUser) -> UserMe:
    """The signed-in user's account, with the email."""
    raise _not_implemented()


@router.get(
    "/{user_id}",
    response_model=UserPublic,
    responses={status.HTTP_404_NOT_FOUND: {"model": ErrorResponse, "description": "No user with this id"}},
)
async def read_user(user_id: ObjectIdStr, claims: CurrentUser) -> UserPublic:
    """Another user's public profile (no email)."""
    raise _not_implemented()
