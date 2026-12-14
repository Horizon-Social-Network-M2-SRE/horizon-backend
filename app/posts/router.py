"""posts module: create a post and read it by id (S3-01)."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pymongo.asynchronous.database import AsyncDatabase

from app.auth.deps import REDIS_UNAVAILABLE, CurrentUser
from app.core.db import get_db
from app.feed.fanout import queue_fan_out
from app.posts.metrics import CREATED
from app.posts.schemas import NewPost, Post, post_out
from app.posts.store import create_post, find_visible_post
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


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_model=Post,
    responses={
        status.HTTP_422_UNPROCESSABLE_CONTENT: {
            "description": "text missing, empty once trimmed, or over 1000 characters"
        }
    },
)
async def publish(body: NewPost, claims: CurrentUser, request: Request) -> Post:
    """Publish a plain-text post. Its author and their connections can read it."""
    doc = await create_post(request.app, claims.user_id, body.text)
    CREATED.inc()
    await queue_fan_out(request.app, str(doc["_id"]))  # into the feeds after this answer (S3-02)
    return post_out(doc)


@router.get(
    "/{post_id}",
    response_model=Post,
    responses={
        status.HTTP_404_NOT_FOUND: {
            "model": ErrorResponse,
            "description": "No post with this id that the caller may read (only its author and their connections)",
        },
        status.HTTP_422_UNPROCESSABLE_CONTENT: {"description": "The id is not a post id"},
    },
)
async def read(post_id: ObjectIdStr, claims: CurrentUser, db: Db) -> Post:
    """A post, for its author and the author's connections. Anyone else gets the 404 of a missing post."""
    doc = await find_visible_post(db, claims.user_id, post_id)
    if doc is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Post not found")
    return post_out(doc)
