"""The Redis feed format, shared by the fan-out (S3-02) and the feed read (S3-03), agreed on #49.

- ``feed:{userId}`` is a sorted set. Member: the post id (24 lowercase hex characters). Score: the
  post's ``createdAt`` in Unix milliseconds. Redis orders equal scores by member, and ObjectIds grow
  with time, so (score, member) is a total order, newest last.
- At most ``FEED_MAX_POSTS`` posts are kept: every write is followed by
  ``ZREMRANGEBYRANK feed:{id} 0 -(FEED_MAX_POSTS + 1)``.
- ``feed:{userId}:built`` marks a feed rebuilt from MongoDB (S3-03). Both keys live
  ``FEED_TTL_SECONDS``.
"""

from datetime import UTC, datetime

FEED_MAX_POSTS = 500
FEED_TTL_SECONDS = 7 * 24 * 3600


def feed_key(user_id: str) -> str:
    return f"feed:{user_id}"


def built_key(user_id: str) -> str:
    return f"feed:{user_id}:built"


def to_score(created_at: datetime) -> int:
    """Unix milliseconds. A naive datetime is taken as UTC (our MongoDB client returns aware ones)."""
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=UTC)
    return int(created_at.timestamp() * 1000)
