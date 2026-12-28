"""interactions module: like and unlike a post (S4-01). The routes are under the post they act on."""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pymongo.asynchronous.database import AsyncDatabase
from redis.asyncio import Redis

from app.auth.deps import REDIS_UNAVAILABLE, CurrentUser
from app.core.db import get_db
from app.core.ratelimit import RATE_LIMITED, enforce
from app.core.redis import get_redis
from app.core.responses import validation_error
from app.interactions.likes import add_like, remove_like
from app.interactions.schemas import LikeState
from app.posts.store import change_count, find_visible_post
from app.users.schemas import ErrorResponse, ObjectIdStr

router = APIRouter(
    prefix="/posts",
    tags=["interactions"],
    responses={
        status.HTTP_401_UNAUTHORIZED: {"model": ErrorResponse, "description": "Missing or invalid token"},
        status.HTTP_404_NOT_FOUND: {
            "model": ErrorResponse,
            "description": "No post with this id that the caller may read (only its author and their connections)",
        },
        status.HTTP_422_UNPROCESSABLE_CONTENT: validation_error("The id is not a post id"),
        **REDIS_UNAVAILABLE,
    },
)

Db = Annotated[AsyncDatabase, Depends(get_db)]


async def _like_rate_limit(request: Request, claims: CurrentUser, redis: Annotated[Redis, Depends(get_redis)]) -> None:
    """Likes and unlikes share a budget per signed-in user, apart from the one for posting: liking
    many posts must not stop someone from publishing."""
    settings = request.app.state.settings
    await enforce(
        redis, "likes", claims.user_id, settings.rate_limit_window_seconds, settings.rate_limit_likes_per_window
    )


async def _readable_post(post_id: ObjectIdStr, claims: CurrentUser, db: Db) -> dict[str, Any]:
    post = await find_visible_post(db, claims.user_id, post_id)
    if post is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Post not found")
    return post


# The limit is checked first (route dependencies run before the parameters), so a 429 costs no MongoDB read.
ReadablePost = Annotated[dict[str, Any], Depends(_readable_post)]
LIKE_LIMIT: dict[str, Any] = {"responses": RATE_LIMITED, "dependencies": [Depends(_like_rate_limit)]}


@router.put("/{post_id}/like", response_model=LikeState, **LIKE_LIMIT)
async def like(post: ReadablePost, claims: CurrentUser, request: Request, db: Db) -> LikeState:
    """Like a post. Liking it again changes nothing and answers the same."""
    added = await add_like(request.app, post["_id"], claims.user_id)
    return LikeState(like_count=await change_count(db, post["_id"], "likeCount", int(added)), liked_by_me=True)


@router.delete("/{post_id}/like", response_model=LikeState, **LIKE_LIMIT)
async def unlike(post: ReadablePost, claims: CurrentUser, db: Db) -> LikeState:
    """Remove the caller's like. Without one, nothing changes and the answer is the same."""
    removed = await remove_like(db, post["_id"], claims.user_id)
    return LikeState(like_count=await change_count(db, post["_id"], "likeCount", -int(removed)), liked_by_me=False)
