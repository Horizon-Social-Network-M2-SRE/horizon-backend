import os
import time
import uuid
from collections.abc import Callable

import pytest

# Must be set before app.main is imported: the app refuses to start without it.
os.environ.setdefault("JWT_SECRET", "test-only-secret-" + "x" * 40)

from fastapi.testclient import TestClient

from app.core.config import Settings
from app.core.redis import create_redis
from app.main import create_app

TEST_MONGODB_URI = os.environ.get("TEST_MONGODB_URI", "mongodb://localhost:27017")
TEST_REDIS_URL = os.environ.get("TEST_REDIS_URL", "redis://localhost:6379/15")
# Set in CI: a missing MongoDB or Redis must fail the run, not silently skip the integration tests.
REQUIRE_SERVICES = os.environ.get("REQUIRE_SERVICES") == "1"
# How long a test waits for /health/ready (#32). A new app opens a new MongoDB client, and its first
# ping (server selection and handshake) can pass the endpoint's 2 s on Docker Desktop for Mac.
READY_WAIT_SECONDS = 15.0
READY_RETRY_SECONDS = 0.25
SERVICES_MESSAGE = "MongoDB or Redis not reachable (set TEST_MONGODB_URI / TEST_REDIS_URL)"
# Set once the services were not ready within READY_WAIT_SECONDS: later tests skip (or fail) at once
# instead of each waiting again, so a run without MongoDB or Redis stays quick.
_services_missing = False


def wait_until_ready(
    ready: Callable[[], bool],
    wait: float = READY_WAIT_SECONDS,
    retry: float = READY_RETRY_SECONDS,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> bool:
    """Calls ``ready`` until it is True or ``wait`` seconds have passed. Always calls it at least once."""
    deadline = clock() + wait
    while not ready():
        if clock() >= deadline:
            return False
        sleep(retry)
    return True


@pytest.fixture
def settings():
    return Settings(
        mongodb_uri=TEST_MONGODB_URI,
        mongodb_db=f"horizon_test_{uuid.uuid4().hex[:12]}",
        redis_url=TEST_REDIS_URL,
        jwt_secret=os.environ["JWT_SECRET"],
        refresh_cookie_path="/auth",  # no /api prefix: tests call the app directly
    )


@pytest.fixture
def app(settings):
    return create_app(settings)


@pytest.fixture
def client(app):
    # https so the Secure refresh cookie is stored and sent like in a browser.
    with TestClient(app, base_url="https://testserver") as c:
        yield c


@pytest.fixture
def services_client(client):
    """Client whose MongoDB and Redis are reachable; skips the test otherwise (fails with REQUIRE_SERVICES=1)."""
    global _services_missing
    if _services_missing or not wait_until_ready(lambda: client.get("/health/ready").status_code == 200):
        _services_missing = True
        if REQUIRE_SERVICES:
            pytest.fail(SERVICES_MESSAGE)
        pytest.skip(SERVICES_MESSAGE)
    yield client
    client.portal.call(client.app.state.redis.flushdb)
    client.portal.call(client.app.state.mongo.drop_database, client.app.state.db.name)


@pytest.fixture
def redis_down(services_client):
    """Points the app at a Redis that refuses connections, then puts the real one back."""
    real = services_client.app.state.redis
    services_client.app.state.redis = create_redis("redis://127.0.0.1:1/0")
    yield
    services_client.portal.call(services_client.app.state.redis.aclose)
    services_client.app.state.redis = real
