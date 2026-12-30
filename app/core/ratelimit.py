"""Rate limiting (S3-10): a Redis counter per identity and fixed window, shared by auth and posts.

One key per identity and window (``INCR``, then ``EXPIRE`` on the first hit so it clears itself),
the same non-atomic-but-safe-enough pattern the feed fan-out already uses for its own TTLs
(``app/feed/fanout.py``). Past the limit the route answers 429 with ``Retry-After`` before it
touches MongoDB. A short window boundary can let a client send one extra burst right at the edge;
accepted here, same as the fixed-window trade-off everywhere else in the codebase.

A Redis outage here is not treated as "no limit": the shared handler in ``app.core.redis`` answers
503 for the same ``RedisError`` subclasses as every other route that needs Redis, fail closed, so
an outage never grants unlimited requests.
"""

import time
from typing import Annotated, Any, Protocol

from fastapi import Depends, HTTPException, Request, status
from prometheus_client import Counter
from redis.asyncio import Redis

from app.core.redis import get_redis
from app.users.schemas import ErrorResponse

RATE_LIMITED: dict[int | str, dict[str, Any]] = {
    status.HTTP_429_TOO_MANY_REQUESTS: {
        "model": ErrorResponse,
        "description": "Too many requests from this client in the current window: retry after Retry-After",
    }
}

# route: the limiter's name (below), not the raw path, so the series stays low-cardinality.
REJECTIONS = Counter("rate_limit_rejections", "Requests refused by a rate limit", ["route"])


class _Identity(Protocol):
    def __call__(self, request: Request) -> str: ...


def by_client_ip(request: Request) -> str:
    """Identity for routes with no signed-in user yet (register, login, Google)."""
    client = request.client
    return client.host if client else "unknown"


async def _hit(redis: Redis, key: str, window_seconds: int) -> int:
    count = await redis.incr(key)
    if count == 1:
        await redis.expire(key, window_seconds)
    return count


async def enforce(redis: Redis, name: str, identity: str, window_seconds: int, limit: int) -> None:
    """Raise 429 once ``identity`` passes ``limit`` hits of ``name`` in the current window.

    The building block behind ``rate_limited`` below; a module whose identity needs its own
    dependency (a signed-in user id, not a request alone, for example) calls this directly instead
    of going through ``rate_limited``'s request-only ``identity`` callable."""
    # Window id in the key: the counter for a past window is simply never incremented again,
    # and still expires on its own via the EXPIRE set on its first hit.
    now = int(time.time())
    window = now // window_seconds
    key = f"ratelimit:{name}:{identity}:{window}"
    count = await _hit(redis, key, window_seconds)
    if count > limit:
        REJECTIONS.labels(name).inc()
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many requests, try again later",
            headers={"Retry-After": str(retry_after(now, window_seconds))},
        )


def retry_after(now: int, window_seconds: int) -> int:
    """Seconds until the current fixed window ends and the counter starts again: what a client must
    wait, not the window's full length (a 429 at second 55 of a 60 s window means wait 5 s, not 60)."""
    return window_seconds - now % window_seconds


def rate_limited(name: str, limit_attr: str, identity: _Identity = by_client_ip):
    """A FastAPI dependency: 429 once ``identity(request)`` passes ``settings.<limit_attr>`` hits
    in the current ``settings.rate_limit_window_seconds`` window. Read from settings at call time
    (not at import time), so tests can set a tiny limit on their own app instance."""

    async def _dependency(request: Request, redis: Annotated[Redis, Depends(get_redis)]) -> None:
        settings = request.app.state.settings
        await enforce(redis, name, identity(request), settings.rate_limit_window_seconds, getattr(settings, limit_attr))

    return _dependency
