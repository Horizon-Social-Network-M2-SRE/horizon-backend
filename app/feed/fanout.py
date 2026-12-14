"""Fan-out on write (S3-02): a new post is added to the Redis feed of its author and of every
accepted connection of the author, so reading a feed (S3-03) is one lookup in Redis.

``POST /posts`` stores the post, then hands its id to ``app.state.fanout`` and answers 201 without
waiting. Two ways to run it (``FANOUT_MODE``), per decision 2 of the decisions log:

- ``celery``: the id is queued on Redis (the Celery broker) and the worker (``app.worker``) runs
  ``fan_out_post``. This is the target setup.
- ``inline``: the api runs ``fan_out_post`` itself in a background task. The fallback named in the
  decisions log, and the default until the worker runs in every environment.

``fan_out_post`` writes to every target whether its feed is marked built or not (#49): skipping a
feed without the marker would lose a post published while that feed is being rebuilt. Writing is
idempotent (``ZADD`` of the same member and score), so a retried task leaves one entry.
"""

import asyncio
import logging
import time
from typing import Protocol

from bson import ObjectId
from fastapi import FastAPI
from prometheus_client import Counter, Histogram
from pymongo.asynchronous.database import AsyncDatabase
from redis.asyncio import Redis

from app.connections.store import accepted_connection_ids
from app.feed.keys import FEED_MAX_POSTS, FEED_TTL_SECONDS, feed_key, to_score
from app.feed.live import live_channel, post_event
from app.posts.store import POSTS

logger = logging.getLogger(__name__)

# Feeds written per Redis pipeline: one round trip per batch, never one per connection.
FANOUT_BATCH = 500

# The task name the api sends and the worker registers.
FANOUT_TASK = "feed.fan_out"

# Exposed by the api (inline mode) or by the worker (celery mode), for S3-05 (#48).
# result: ok; no_post (deleted in between); error (one failed attempt, the worker may retry it);
# gave_up (the post did not reach its feeds: retries exhausted, an error not retried, or any error
# in inline mode). Alert on gave_up, not on error.
FANOUT_RUNS = Counter(
    "feed_fanout_runs",
    "Fan-out runs by result: ok, no_post (deleted), error (an attempt), gave_up (a post)",
    ["result"],
)
for _result in ("ok", "no_post", "error", "gave_up"):
    FANOUT_RUNS.labels(_result)
FANOUT_SECONDS = Histogram(
    "feed_fanout_duration_seconds",
    "Time to write one post into all its feeds",
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.0, 5.0),
)
FANOUT_FEEDS = Histogram(
    "feed_fanout_feeds", "Feeds written for one post", buckets=(1, 2, 5, 10, 25, 50, 100, 250, 500, 1000, 5000)
)
FANOUT_NOT_QUEUED = Counter(
    "feed_fanout_not_queued", "Posts stored but not handed to the fan-out (broker down): feeds catch up at rebuild"
)


async def fan_out_post(db: AsyncDatabase, redis: Redis, post_id: str) -> int | None:
    """Adds the post to its author's feed and to the feeds of the author's accepted connections.

    Returns the number of feeds written, or None if the post no longer exists."""
    post = await db[POSTS].find_one({"_id": ObjectId(post_id)}, {"authorId": 1, "createdAt": 1})
    if post is None:
        return None
    member, score = str(post["_id"]), to_score(post["createdAt"])
    event = post_event(member, str(post["authorId"]), post["createdAt"])  # S3-04: the live push
    targets = [post["authorId"], *await accepted_connection_ids(db, post["authorId"])]
    for start in range(0, len(targets), FANOUT_BATCH):
        pipe = redis.pipeline(transaction=False)
        for user_id in targets[start : start + FANOUT_BATCH]:
            key = feed_key(str(user_id))
            pipe.zadd(key, {member: score})
            pipe.zremrangebyrank(key, 0, -(FEED_MAX_POSTS + 1))
            # NX: a key created here (its user has not read their feed yet) expires like any feed,
            # and the TTL of an active reader's feed, which the read path extends, is left alone.
            pipe.expire(key, FEED_TTL_SECONDS, nx=True)
            # After the write, so a client that reads its feed on this event finds the post.
            pipe.publish(live_channel(str(user_id)), event)
        await pipe.execute()
    return len(targets)


async def measured_fan_out(db: AsyncDatabase, redis: Redis, post_id: str) -> int | None:
    """``fan_out_post`` with its metrics and a log line on failure. Errors are raised again, so the
    worker can retry them."""
    start = time.perf_counter()
    try:
        written = await fan_out_post(db, redis, post_id)
    except Exception:
        FANOUT_RUNS.labels("error").inc()
        logger.exception("fan-out of post %s failed", post_id)
        raise
    FANOUT_SECONDS.observe(time.perf_counter() - start)
    if written is None:
        FANOUT_RUNS.labels("no_post").inc()
    else:
        FANOUT_RUNS.labels("ok").inc()
        FANOUT_FEEDS.observe(written)
    return written


class FanOut(Protocol):
    async def send(self, post_id: str) -> None: ...

    async def close(self) -> None: ...


class InlineFanOut:
    """Runs the fan-out in the api process, after the response. Fallback of decision 2."""

    def __init__(self, app: FastAPI) -> None:
        self._app = app
        self._tasks: set[asyncio.Task] = set()

    async def send(self, post_id: str) -> None:
        task = asyncio.create_task(self._run(post_id))
        self._tasks.add(task)  # a task nobody references can be garbage-collected mid-run
        task.add_done_callback(self._tasks.discard)

    async def _run(self, post_id: str) -> None:
        state = self._app.state
        try:
            await measured_fan_out(state.db, state.redis, post_id)
        except Exception:  # noqa: BLE001 - logged by measured_fan_out; the feeds catch up at their rebuild
            # No retry in this mode: the first error is final.
            FANOUT_RUNS.labels("gave_up").inc()

    async def drain(self) -> None:
        """Waits for the fan-outs in progress (shutdown, tests)."""
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)

    async def close(self) -> None:
        await self.drain()


class CeleryFanOut:
    """Queues the post id on the Celery broker. The worker (``app.worker``) runs the fan-out."""

    def __init__(self, broker_url: str) -> None:
        from celery import Celery  # imported here: the inline mode does not need Celery loaded

        self._celery = Celery("horizon-api", broker=broker_url)
        self._celery.conf.update(
            # A broker that is down must not hold POST /posts: fail fast, the post is stored anyway.
            broker_connection_timeout=2,
            broker_transport_options={"socket_connect_timeout": 2, "socket_timeout": 2},
            task_publish_retry=False,
        )

    async def send(self, post_id: str) -> None:
        # Publishing is a blocking network call: keep it off the event loop.
        await asyncio.to_thread(self._celery.send_task, FANOUT_TASK, args=[post_id], retry=False)

    async def close(self) -> None:
        await asyncio.to_thread(self._celery.close)


def create_fan_out(app: FastAPI, mode: str, broker_url: str) -> FanOut:
    return CeleryFanOut(broker_url) if mode == "celery" else InlineFanOut(app)


async def queue_fan_out(app: FastAPI, post_id: str) -> None:
    """Hands a stored post to the fan-out. Never fails the request: if the broker is down the post
    stays stored, the failure is counted, and the feeds see the post at their next rebuild (S3-03)."""
    try:
        await app.state.fanout.send(post_id)
    except Exception:
        FANOUT_NOT_QUEUED.inc()
        logger.warning("post %s stored but not queued for fan-out", post_id, exc_info=True)
