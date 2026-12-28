"""feed module: GET /feed, the newest posts of the caller and their connections (S3-03), newer with
``since`` (catch-up) or older with ``before`` (Show more)."""

from typing import Annotated

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel
from pymongo.asynchronous.database import AsyncDatabase
from redis.asyncio import Redis

from app.auth.deps import REDIS_UNAVAILABLE, CurrentUser
from app.core.db import get_db
from app.core.redis import get_redis
from app.core.responses import validation_error
from app.feed.store import FeedPosition, InvalidCursor, read_feed
from app.posts.schemas import Post
from app.posts.store import POSTS, with_authors
from app.users.schemas import ErrorResponse

CURSOR_MAX_LENGTH = 64

router = APIRouter(
    prefix="/feed",
    tags=["feed"],
    responses={
        status.HTTP_401_UNAUTHORIZED: {"model": ErrorResponse, "description": "Missing or invalid token"},
        **REDIS_UNAVAILABLE,
    },
)


class FeedPage(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    items: list[Post] = Field(description="Newest first, each as `/posts` shows it")
    cursor: str | None = Field(
        description="Position of the newest item, to pass as `since` on the next call (after a reconnect). "
        "The `since` given when there is nothing newer; null for an empty feed."
    )
    has_more: bool = Field(description="With `since`: newer posts remain, call again with this cursor")
    older: str | None = Field(
        description="Position of the oldest item, to pass as `before` for the next older page (Show more). "
        "Null when no older post remains in the feed, and always null with `since`."
    )


async def _hydrate(db: AsyncDatabase, post_ids: list[str], reader_id: str) -> list[Post]:
    """The posts with their authors, in the feed's order. A post or author deleted since the fan-out
    is skipped (``with_authors`` leaves out a post whose author is gone)."""
    found = {doc["_id"]: doc async for doc in db[POSTS].find({"_id": {"$in": [ObjectId(p) for p in post_ids]}})}
    return await with_authors(db, [found[oid] for oid in map(ObjectId, post_ids) if oid in found], reader_id)


@router.get(
    "",
    response_model=FeedPage,
    responses={
        status.HTTP_422_UNPROCESSABLE_CONTENT: validation_error(
            "limit outside 1..50, a since or before not from /feed, or since and before together"
        )
    },
)
async def get_feed(
    claims: CurrentUser,
    db: Annotated[AsyncDatabase, Depends(get_db)],
    redis: Annotated[Redis, Depends(get_redis)],
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
    since: Annotated[
        str | None,
        Query(max_length=CURSOR_MAX_LENGTH, description="`cursor` of a previous page: only newer posts"),
    ] = None,
    before: Annotated[
        str | None,
        Query(max_length=CURSOR_MAX_LENGTH, description="`older` of a previous page: only older posts"),
    ] = None,
) -> FeedPage:
    if since is not None and before is not None:
        raise _invalid("since", "since and before cannot be used together")
    newer_than = _position("since", since)
    older_than = _position("before", before)
    page = await read_feed(db, redis, claims.user_id, limit, since=newer_than, before=older_than)
    newest = page.positions[0].encode() if page.positions else since
    return FeedPage(
        items=await _hydrate(db, [p.post_id for p in page.positions], claims.user_id),
        cursor=newest,
        has_more=page.has_more,
        older=page.positions[-1].encode() if page.has_older else None,
    )


def _invalid(name: str, msg: str) -> HTTPException:
    detail = [{"type": "value_error", "loc": ["query", name], "msg": msg}]
    return HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=detail)


def _position(name: str, cursor: str | None) -> FeedPosition | None:
    try:
        return FeedPosition.decode(cursor) if cursor is not None else None
    except InvalidCursor:
        raise _invalid(name, f"{name} is not a feed cursor") from None
