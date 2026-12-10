"""Which Redis errors answer 503 (#36): only those that mean Redis cannot serve right now. A
WRONGTYPE or a script error is a bug in our code: it must not tell the client to retry, and it
must not be logged as Redis being down. The test client re-raises unhandled errors; in production
Starlette's ServerErrorMiddleware turns them into a 500."""

import pytest
from redis.exceptions import (
    BusyLoadingError,
    NoScriptError,
    OutOfMemoryError,
    ReadOnlyError,
    ResponseError,
)
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

from app.auth.tokens import REFRESH_PREFIX, _hash
from tests.test_auth_redis_outage import (
    COOKIE,
    _assert_unavailable,
    _start,
    google,  # noqa: F401
)

OUTAGES = [
    RedisConnectionError("Error 111 connecting to redis:6379. Connection refused."),
    RedisTimeoutError("Timeout reading from socket"),
    BusyLoadingError("Redis is loading the dataset in memory"),
    ReadOnlyError("You can't write against a read only replica."),
    OutOfMemoryError("command not allowed when used memory > 'maxmemory'."),
]
BUGS = [
    ResponseError("WRONGTYPE Operation against a key holding the wrong kind of value"),
    NoScriptError("No matching script. Please use EVAL."),
    ResponseError("ERR Error running script, @user_script:1: Script attempted to access nonexistent global variable"),
]


class _Fails:
    """The real Redis, except that ``command`` raises ``error``."""

    def __init__(self, real, command, error):
        self._real, self._command, self._error = real, command, error

    def __getattr__(self, name):
        if name == self._command:

            async def fail(*args, **kwargs):
                raise self._error

            return fail
        return getattr(self._real, name)


@pytest.fixture
def redis_raising(services_client):
    """Call with (command, error) to make that Redis command fail; the real client is put back."""
    real = services_client.app.state.redis

    def install(command, error):
        services_client.app.state.redis = _Fails(real, command, error)

    yield install
    services_client.app.state.redis = real


def _refresh(client):
    return client.post("/auth/refresh", headers={"Cookie": f"{COOKIE}=abc"})


# ---------- the shared handler (API routes) ----------


@pytest.mark.parametrize("error", OUTAGES, ids=lambda e: type(e).__name__)
def test_an_outage_answers_503(services_client, redis_raising, error):
    redis_raising("getdel", error)
    _assert_unavailable(_refresh(services_client))


@pytest.mark.parametrize("error", BUGS, ids=lambda e: str(e).split()[0])
def test_a_redis_bug_is_not_a_503(services_client, redis_raising, error):
    redis_raising("getdel", error)
    with pytest.raises(type(error)):
        _refresh(services_client)


def test_a_real_wrongtype_is_not_a_503(services_client):
    """The case from the #31 review, against the real Redis: the refresh key holds a list."""
    redis = services_client.app.state.redis
    key = REFRESH_PREFIX + _hash("abc")
    services_client.portal.call(redis.rpush, key, "not-a-string")
    try:
        with pytest.raises(ResponseError, match="WRONGTYPE"):
            _refresh(services_client)
    finally:
        services_client.portal.call(redis.delete, key)


def test_a_redis_bug_is_not_logged_as_redis_unavailable(services_client, redis_raising, caplog):
    redis_raising("getdel", BUGS[0])
    with caplog.at_level("WARNING", logger="app.core.redis"), pytest.raises(ResponseError):
        _refresh(services_client)
    assert not any("Redis unavailable" in r.getMessage() for r in caplog.records)


# ---------- Google: browser navigations ----------


@pytest.mark.usefixtures("google")
@pytest.mark.parametrize("error", OUTAGES, ids=lambda e: type(e).__name__)
def test_google_start_goes_back_to_sign_in_on_an_outage(services_client, redis_raising, error):
    redis_raising("set", error)
    response = services_client.get("/auth/google/start", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/login?error=google_failed"


@pytest.mark.usefixtures("google")
def test_google_start_does_not_hide_a_redis_bug(services_client, redis_raising):
    redis_raising("set", BUGS[0])
    with pytest.raises(ResponseError):
        services_client.get("/auth/google/start", follow_redirects=False)


@pytest.mark.usefixtures("google")
@pytest.mark.parametrize("error", OUTAGES, ids=lambda e: type(e).__name__)
def test_google_callback_goes_back_to_sign_in_on_an_outage(services_client, redis_raising, error):
    state = _start(services_client)
    redis_raising("getdel", error)
    response = services_client.get(
        "/auth/google/callback", params={"code": "existing", "state": state}, follow_redirects=False
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/login?error=google_failed"
    assert services_client.cookies.get(COOKIE) is None


@pytest.mark.usefixtures("google")
def test_google_callback_does_not_hide_a_redis_bug(services_client, redis_raising):
    state = _start(services_client)
    redis_raising("getdel", BUGS[0])
    with pytest.raises(ResponseError):
        services_client.get(
            "/auth/google/callback", params={"code": "existing", "state": state}, follow_redirects=False
        )
    assert services_client.cookies.get(COOKIE) is None
