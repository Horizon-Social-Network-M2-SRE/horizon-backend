"""feed module: GET /feed, the newest posts of the caller and their connections (S3-03)."""

from datetime import datetime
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
from app.feed.store import FeedPosition, InvalidCursor, read_feed
from app.posts.store import POSTS
from app.users.schemas import ErrorResponse, ObjectIdStr
from app.users.store import USERS

CURSOR_MAX_LENGTH = 64

router = APIRouter(
    prefix="/feed",
    tags=["feed"],
    responses={
        status.HTTP_401_UNAUTHORIZED: {"model": ErrorResponse, "description": "Missing or invalid token"},
        **REDIS_UNAVAILABLE,
    },
)


class _Camel(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


class FeedAuthor(_Camel):
    id: ObjectIdStr
    first_name: str
    last_name: str
    avatar_url: str | None = None


class FeedItem(_Camel):
    id: ObjectIdStr
    author: FeedAuthor
    text: str
    created_at: datetime


class FeedPage(_Camel):
    items: list[FeedItem] = Field(description="Newest first")
    cursor: str | None = Field(
        description="Position of the newest item, to pass as `since` on the next call (after a reconnect). "
        "The `since` given when there is nothing newer; null for an empty feed."
    )
    has_more: bool = Field(description="With `since`: newer posts remain, call again with this cursor")


async def _hydrate(db: AsyncDatabase, post_ids: list[str]) -> list[FeedItem]:
    """Posts and their authors, in the feed's order. A post or author deleted since the fan-out is skipped."""
    posts = {doc["_id"]: doc async for doc in db[POSTS].find({"_id": {"$in": [ObjectId(p) for p in post_ids]}})}
    author_ids = list({doc["authorId"] for doc in posts.values()})
    authors = {
        doc["_id"]: doc
        async for doc in db[USERS].find({"_id": {"$in": author_ids}}, {"firstName": 1, "lastName": 1, "avatarUrl": 1})
    }
    items = []
    for post_id in post_ids:
        post = posts.get(ObjectId(post_id))
        author = post and authors.get(post["authorId"])
        if post is None or author is None:
            continue
        items.append(
            FeedItem(
                id=post_id,
                author=FeedAuthor(
                    id=str(author["_id"]),
                    first_name=author["firstName"],
                    last_name=author["lastName"],
                    avatar_url=author.get("avatarUrl"),
                ),
                text=post["text"],
                created_at=post["createdAt"],
            )
        )
    return items


@router.get(
    "",
    response_model=FeedPage,
    responses={
        status.HTTP_422_UNPROCESSABLE_CONTENT: {"description": "limit outside 1..50, or a since not from /feed"}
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
) -> FeedPage:
    try:
        position = FeedPosition.decode(since) if since is not None else None
    except InvalidCursor:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=[{"type": "value_error", "loc": ["query", "since"], "msg": "since is not a feed cursor"}],
        ) from None
    page = await read_feed(db, redis, claims.user_id, limit, position)
    newest = page.positions[0].encode() if page.positions else since
    return FeedPage(
        items=await _hydrate(db, [p.post_id for p in page.positions]),
        cursor=newest,
        has_more=page.has_more,
    )
