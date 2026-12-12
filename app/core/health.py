import asyncio
import logging
from collections.abc import Awaitable
from typing import Literal

from fastapi import APIRouter, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.core.db import ping_mongo
from app.core.redis import ping_redis

router = APIRouter(tags=["health"])
logger = logging.getLogger(__name__)

CHECK_TIMEOUT_SECONDS = 2.0


@router.get("/health")
async def health() -> dict[str, str]:
    """Liveness: the process is up. Does not touch MongoDB or Redis."""
    return {"status": "ok"}


async def _check(name: str, coro: Awaitable[None]) -> str:
    try:
        await asyncio.wait_for(coro, CHECK_TIMEOUT_SECONDS)
    except Exception as exc:  # noqa: BLE001
        # The response only says "down"; the log says why (timeout, refused, auth...).
        logger.warning("readiness check failed for %s: %r", name, exc)
        return "down"
    return "ok"


class Readiness(BaseModel):
    """Answer of ``/health/ready``, the same shape for 200 and 503."""

    status: Literal["ok", "unavailable"]
    checks: dict[str, Literal["ok", "down"]] = Field(examples=[{"mongodb": "ok", "redis": "down"}])


@router.get(
    "/health/ready",
    response_model=Readiness,
    responses={
        status.HTTP_503_SERVICE_UNAVAILABLE: {
            "model": Readiness,
            "description": "MongoDB or Redis did not answer its ping within 2 s",
        }
    },
)
async def ready(request: Request) -> JSONResponse:
    """Readiness: MongoDB and Redis answer a ping. 503 if either is down."""
    state = request.app.state
    mongo, redis = await asyncio.gather(
        _check("mongodb", ping_mongo(state.db)),
        _check("redis", ping_redis(state.redis)),
    )
    checks = {"mongodb": mongo, "redis": redis}
    ok = all(v == "ok" for v in checks.values())
    return JSONResponse(
        {"status": "ok" if ok else "unavailable", "checks": checks},
        status_code=status.HTTP_200_OK if ok else status.HTTP_503_SERVICE_UNAVAILABLE,
    )
