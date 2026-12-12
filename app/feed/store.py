"""A user's feed in Redis (S3-03): read, cache-aside rebuild from MongoDB, ``since`` cursor.

Contract with the fan-out (S3-02), proposed here:

- ``feed:{userId}`` is a sorted set. Member: the post id (24 hex characters). Score: the post's
  ``createdAt`` in Unix milliseconds. Redis orders equal scores by member, and ObjectIds grow with
  time, so (score, member) is a total order, newest last.
- The fan-out adds a new post with ``ZADD feed:{id} <ms> <postId>`` for every connection, then trims
  with ``ZREMRANGEBYRANK feed:{id} 0 -(FEED_MAX_POSTS + 1)``. It does not need to check anything else.
- ``feed:{userId}:built`` marks a feed rebuilt from MongoDB. Without it the sorted set may hold only
  what the fan-out added since it expired, so the reader rebuilds first. The rebuild adds to the set
  (never deletes it), so a post fanned out during the rebuild is kept.
"""

import base64
import binascii
from dataclasses import dataclass
from datetime import UTC, datetime

from bson import ObjectId
from pymongo.asynchronous.database import AsyncDatabase
from redis.asyncio import Redis

from app.connections.store import CONNECTIONS, ConnectionStatus
from app.feed.metrics import FEED_READS
from app.posts.store import POSTS

FEED_MAX_POSTS = 500
FEED_TTL_SECONDS = 7 * 24 * 3600


def feed_key(user_id: str) -> str:
    return f"feed:{user_id}"


def built_key(user_id: str) -> str:
    return f"feed:{user_id}:built"


def to_score(created_at: datetime) -> int:
    """Unix milliseconds. MongoDB returns naive datetimes, which are UTC."""
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=UTC)
    return int(created_at.timestamp() * 1000)


class InvalidCursor(ValueError):
    pass


@dataclass(frozen=True, order=True)
class FeedPosition:
    """Where a post sits in the feed. Compared as (score, post_id), the order Redis uses."""

    score: int
    post_id: str

    def encode(self) -> str:
        return base64.urlsafe_b64encode(f"{self.score}:{self.post_id}".encode()).decode().rstrip("=")

    @classmethod
    def decode(cls, cursor: str) -> "FeedPosition":
        try:
            raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode("ascii")
            score, post_id = raw.split(":")
            position = cls(int(score), post_id)
        except (ValueError, binascii.Error, UnicodeDecodeError):
            raise InvalidCursor(cursor) from None
        if position.score < 0 or not ObjectId.is_valid(post_id) or post_id != post_id.lower():
            raise InvalidCursor(cursor)
        return position


@dataclass(frozen=True)
class FeedSlice:
    positions: list[FeedPosition]  # newest first
    has_more: bool  # with since: newer posts remain after this slice


async def connection_ids(db: AsyncDatabase, user_id: ObjectId) -> list[ObjectId]:
    """Accounts with an accepted connection to ``user_id``, in either direction."""
    cursor = db[CONNECTIONS].find(
        {"status": ConnectionStatus.ACCEPTED, "$or": [{"requesterId": user_id}, {"addresseeId": user_id}]},
        {"requesterId": 1, "addresseeId": 1},
    )
    return [doc["addresseeId"] if doc["requesterId"] == user_id else doc["requesterId"] async for doc in cursor]


async def rebuild_feed(db: AsyncDatabase, redis: Redis, user_id: str) -> None:
    """The newest posts of the user and their connections, added to ``feed:{id}``, then marked built."""
    me = ObjectId(user_id)
    authors = [me, *await connection_ids(db, me)]
    cursor = (
        db[POSTS]
        .find({"authorId": {"$in": authors}}, {"createdAt": 1})
        .sort([("createdAt", -1), ("_id", -1)])
        .limit(FEED_MAX_POSTS)
    )
    entries = {str(doc["_id"]): to_score(doc["createdAt"]) async for doc in cursor}
    key = feed_key(user_id)
    pipe = redis.pipeline(transaction=True)
    if entries:
        pipe.zadd(key, entries)
        pipe.zremrangebyrank(key, 0, -(FEED_MAX_POSTS + 1))
        pipe.expire(key, FEED_TTL_SECONDS)
    pipe.set(built_key(user_id), "1", ex=FEED_TTL_SECONDS)
    await pipe.execute()


async def read_feed(
    db: AsyncDatabase, redis: Redis, user_id: str, limit: int, since: FeedPosition | None = None
) -> FeedSlice:
    """The newest ``limit`` posts or, with ``since``, the ``limit`` posts right after it (catch-up)."""
    if await redis.exists(built_key(user_id)):
        FEED_READS.labels("cache").inc()
    else:
        await rebuild_feed(db, redis, user_id)
        FEED_READS.labels("rebuilt").inc()
    key = feed_key(user_id)
    # An active reader keeps their feed: both keys live another TTL from now.
    pipe = redis.pipeline(transaction=False)
    pipe.expire(key, FEED_TTL_SECONDS)
    pipe.expire(built_key(user_id), FEED_TTL_SECONDS)
    await pipe.execute()

    if since is None:
        rows = await redis.zrevrange(key, 0, limit - 1, withscores=True)
        return FeedSlice([FeedPosition(int(s), m) for m, s in rows], has_more=False)

    # Strictly after `since` in (score, member) order: same-millisecond posts with a greater id,
    # then every later millisecond. Read one extra to know whether more remain.
    same_ms = await redis.zrangebyscore(key, since.score, since.score, withscores=True)
    newer = [FeedPosition(int(s), m) for m, s in same_ms if m > since.post_id]
    later = await redis.zrangebyscore(key, f"({since.score}", "+inf", start=0, num=limit + 1, withscores=True)
    newer += [FeedPosition(int(s), m) for m, s in later]
    return FeedSlice(sorted(newer[:limit], reverse=True), has_more=len(newer) > limit)
