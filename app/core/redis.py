"""Redis connection. One connection pool per process, opened in the app lifespan."""

import logging

from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse
from redis.asyncio import Redis
from redis.exceptions import RedisError

logger = logging.getLogger(__name__)

# Sessions, refresh tokens and sign-outs live in Redis: without it no token can be issued,
# rotated or checked. The request is refused (fail closed) with a 503 the client can retry.
REDIS_UNAVAILABLE_DETAIL = "Session check unavailable, try again shortly"
REDIS_RETRY_AFTER_SECONDS = 5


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
    """Any Redis error a route does not handle itself answers 503 with Retry-After, never a 500.

    Code that can do without Redis (the profile cache) catches ``RedisError`` itself and goes on."""
    app.add_exception_handler(RedisError, _redis_unavailable)
