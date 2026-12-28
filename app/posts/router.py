"""posts module: create a post and read it by id (S3-01)."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pymongo.asynchronous.database import AsyncDatabase
from redis.asyncio import Redis

from app.auth.deps import REDIS_UNAVAILABLE, CurrentUser
from app.core.db import get_db
from app.core.ratelimit import RATE_LIMITED, enforce
from app.core.redis import get_redis
from app.core.responses import validation_error
from app.feed.fanout import queue_fan_out
from app.posts.metrics import CREATED
from app.posts.schemas import NewPost, Post, post_out
from app.posts.store import create_post, find_author, find_visible_post, with_authors
from app.users.schemas import ErrorResponse, ObjectIdStr

router = APIRouter(
    prefix="/posts",
    tags=["posts"],
    responses={
        status.HTTP_401_UNAUTHORIZED: {"model": ErrorResponse, "description": "Missing or invalid token"},
        **REDIS_UNAVAILABLE,
    },
)

Db = Annotated[AsyncDatabase, Depends(get_db)]


async def publish_rate_limit(
    request: Request, claims: CurrentUser, redis: Annotated[Redis, Depends(get_redis)]
) -> None:
    """Posting's own budget, per signed-in user (S3-10): unlike register and login it has a user
    id to key on, so one account's flood does not spend another's budget.
    Comments (S4-02) and shares (S4-03) spend it too: they all put text in front of other people."""
    settings = request.app.state.settings
    await enforce(
        redis, "posts", claims.user_id, settings.rate_limit_window_seconds, settings.rate_limit_posts_per_window
    )


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_model=Post,
    responses={
        status.HTTP_404_NOT_FOUND: {"model": ErrorResponse, "description": "The account no longer exists"},
        status.HTTP_422_UNPROCESSABLE_CONTENT: validation_error(
            "text missing, empty once trimmed, or over 1000 characters"
        ),
        **RATE_LIMITED,
    },
    dependencies=[Depends(publish_rate_limit)],
)
async def publish(body: NewPost, claims: CurrentUser, request: Request) -> Post:
    """Publish a plain-text post. Its author and their connections can read it."""
    # The author first: a token can outlive its account, and a post must never be stored without one.
    author = await find_author(request.app.state.db, claims.user_id)
    if author is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    doc = await create_post(request.app, claims.user_id, body.text)
    CREATED.inc()
    await queue_fan_out(request.app, str(doc["_id"]))  # into the feeds after this answer (S3-02)
    return post_out(doc, author, liked_by_me=False)


@router.get(
    "/{post_id}",
    response_model=Post,
    responses={
        status.HTTP_404_NOT_FOUND: {
            "model": ErrorResponse,
            "description": "No post with this id that the caller may read (only its author and their connections)",
        },
        status.HTTP_422_UNPROCESSABLE_CONTENT: validation_error("The id is not a post id"),
    },
)
async def read(post_id: ObjectIdStr, claims: CurrentUser, db: Db) -> Post:
    """A post, for its author and the author's connections. Anyone else gets the 404 of a missing post."""
    doc = await find_visible_post(db, claims.user_id, post_id)
    posts = await with_authors(db, [doc], claims.user_id) if doc is not None else []
    if not posts:  # missing, not readable by the caller, or its author's account is gone
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Post not found")
    return posts[0]
