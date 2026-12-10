"""Redis connection. One connection pool per process, opened in the app lifespan."""

import logging

from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse
from redis.asyncio import Redis
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import OutOfMemoryError, ReadOnlyError
from redis.exceptions import TimeoutError as RedisTimeoutError

logger = logging.getLogger(__name__)

# Sessions, refresh tokens and sign-outs live in Redis: without it no token can be issued,
# rotated or checked. The request is refused (fail closed) with a 503 the client can retry.
REDIS_UNAVAILABLE_DETAIL = "Session check unavailable, try again shortly"
REDIS_RETRY_AFTER_SECONDS = 5

# The errors that mean Redis cannot serve right now, so a retry can work: unreachable, timed out,
# still loading its data (BusyLoadingError is a ConnectionError), a read-only replica after a
# failover, or full (OOM). Any other RedisError (WRONGTYPE, a script error...) is a bug in our code:
# it stays a 500, so the client does not retry it and the alert does not point at Redis.
REDIS_OUTAGE_ERRORS: tuple[type[Exception], ...] = (
    RedisConnectionError,
    RedisTimeoutError,
    ReadOnlyError,
    OutOfMemoryError,
)


def create_redis(url: str) -> Redis:
    return Redis.from_url(url, decode_responses=True, socket_connect_timeout=2, socket_timeout=2)


async def ping_redis(redis: Redis) -> None:
    await redis.ping()


def get_redis(request: Request) -> Redis:
    """FastAPI dependency: the shared Redis client."""
    return request.app.state.redis


def redis_unavailable_response() -> JSONResponse:
    return JSONResponse(
        {"detail": REDIS_UNAVAILABLE_DETAIL},
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        headers={"Retry-After": str(REDIS_RETRY_AFTER_SECONDS)},
    )


async def _redis_unavailable(request: Request, exc: Exception) -> JSONResponse:
    logger.warning("Redis unavailable on %s %s: %r", request.method, request.url.path, exc)
    return redis_unavailable_response()


def install_redis_error_handler(app: FastAPI) -> None:
    """A Redis outage a route does not handle itself answers 503 with Retry-After, never a 500.

    Only ``REDIS_OUTAGE_ERRORS``: other Redis errors are bugs and answer a 500 like any other.
    Code that can do without Redis (the profile cache) catches ``RedisError`` itself and goes on."""
    for error in REDIS_OUTAGE_ERRORS:
        app.add_exception_handler(error, _redis_unavailable)
