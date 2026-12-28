"""The Celery worker (decision 2: Celery with Redis as the broker, from the backend image).

Run it with::

    celery -A app.worker worker --pool solo --loglevel INFO

``--pool solo``: one task at a time in one process, which keeps one event loop and one MongoDB and
Redis client for the whole life of the worker. A fan-out is mostly waiting on Redis; to go faster,
run more workers (replicas) rather than more pools. Its metrics are served on
``WORKER_METRICS_PORT`` (9101) for Prometheus.
"""

import asyncio
import logging
from dataclasses import dataclass

from celery import Celery, Task
from celery.signals import worker_init, worker_shutdown
from prometheus_client import start_http_server
from pymongo import AsyncMongoClient
from pymongo.asynchronous.database import AsyncDatabase
from pymongo.errors import AutoReconnect, ConnectionFailure
from redis.asyncio import Redis

from app.core.config import get_settings
from app.core.db import create_mongo_client
from app.core.redis import REDIS_OUTAGE_ERRORS, create_redis
from app.feed.fanout import FANOUT_RUNS, FANOUT_TASK, measured_fan_out

logger = logging.getLogger(__name__)

# Outages worth retrying: the task is idempotent, so running it again is always safe.
RETRYABLE = (*REDIS_OUTAGE_ERRORS, ConnectionFailure, AutoReconnect)

# With Redis as the broker, a task whose worker was killed (SIGKILL, OOM, node lost) stays in the "unacked"
# hash until this delay has passed, then another worker takes it. The default is one hour: a pod kill
# would hide the post from the feeds for that long. It must stay above the longest retry delay
# (RETRY_BACKOFF_MAX), because a task waiting for its retry is unacked too and would run twice.
VISIBILITY_TIMEOUT_SECONDS = 60
RETRY_BACKOFF_MAX = 30

celery_app = Celery("horizon", broker=get_settings().redis_url)
celery_app.conf.update(
    # At least once: a task is acknowledged after it ran, so a worker that dies mid-task leaves it
    # to another one (after the visibility timeout). Safe because the fan-out is idempotent.
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    broker_transport_options={"visibility_timeout": VISIBILITY_TIMEOUT_SECONDS},
    broker_connection_retry_on_startup=True,
    task_ignore_result=True,
)


@dataclass
class _Clients:
    mongo: AsyncMongoClient
    db: AsyncDatabase
    redis: Redis


_runner: asyncio.Runner | None = None
_clients: _Clients | None = None


def _run(coro):
    """Runs ``coro`` on the worker's one event loop. The async clients are tied to that loop."""
    global _runner
    if _runner is None:
        _runner = asyncio.Runner()
    return _runner.run(coro)


async def _connected() -> _Clients:
    global _clients
    if _clients is None:
        settings = get_settings()
        mongo = create_mongo_client(settings.mongodb_uri)
        _clients = _Clients(mongo, mongo[settings.mongodb_db], create_redis(settings.redis_url))
    return _clients


async def _fan_out(post_id: str) -> int | None:
    clients = await _connected()
    return await measured_fan_out(clients.db, clients.redis, post_id)


class _FanOutTask(Task):
    def on_failure(self, exc, task_id, args, kwargs, einfo) -> None:
        """The task failed for good: retries exhausted, or an error that is not retried. The post
        reached none of its feeds; they catch up at their next rebuild (S3-03)."""
        FANOUT_RUNS.labels("gave_up").inc()
        logger.error("fan-out of post %s gave up: %r", args[0] if args else "?", exc)


@celery_app.task(
    base=_FanOutTask,
    name=FANOUT_TASK,
    autoretry_for=RETRYABLE,
    retry_backoff=True,
    retry_backoff_max=RETRY_BACKOFF_MAX,
    retry_jitter=True,
    max_retries=5,
)
def fan_out(post_id: str) -> int | None:
    return _run(_fan_out(post_id))


def close() -> None:
    """Closes the clients and the event loop (worker shutdown, tests)."""
    global _runner, _clients
    if _runner is None:
        return
    if _clients is not None:
        clients = _clients
        _runner.run(clients.redis.aclose())
        _runner.run(clients.mongo.close())
    _runner.close()
    _runner, _clients = None, None


@worker_init.connect
def _serve_metrics(**_) -> None:
    port = get_settings().worker_metrics_port
    start_http_server(port)
    logger.info("worker metrics on :%d/metrics", port)


@worker_shutdown.connect
def _close(**_) -> None:
    close()
