"""First Google sign-in on an account registered with a password (#34): the password is removed
only once no session opened with it can outlive it, even when Redis fails in the middle."""

import pytest
from redis.exceptions import TimeoutError as RedisTimeoutError

from app.auth.google_routes import REVOKE_PENDING
from app.auth.security import hash_password
from app.auth.tokens import issue_tokens
from app.users.store import USERS
from tests.test_google import (
    EXISTING,
    _callback,
    _start,
    google,  # noqa: F401
)

PASSWORD = "pass-word-1"
FAILED = "/login?error=google_failed"


class _Revokes:
    """The real Redis, with control over each pass of ``revoke_user_sessions`` (one SCAN each).

    ``slip_in``: a password login lands right after the first pass, before the account changes.
    ``fail_on``: the passes (1-based) whose SCAN times out, as Redis dying mid-callback would.
    """

    def __init__(self, real, settings, user_id, slip_in=False, fail_on=()):
        self._real, self._settings, self._user_id = real, settings, user_id
        self._slip_in, self._fail_on = slip_in, set(fail_on)
        self.passes = 0
        self.slipped = None

    def __getattr__(self, name):
        return getattr(self._real, name)

    async def scan_iter(self, *args, **kwargs):
        self.passes += 1
        if self.passes in self._fail_on:
            raise RedisTimeoutError("Timeout reading from socket")
        async for key in self._real.scan_iter(*args, **kwargs):
            yield key
        if self.passes == 1 and self._slip_in:
            self.slipped = await issue_tokens(self._real, self._user_id, self._settings)


@pytest.fixture
def account(services_client):
    """An account registered with the Google owner's email, and a session opened with its password."""
    db = services_client.app.state.db
    services_client.portal.call(
        db[USERS].insert_one, {"email": EXISTING.email, "passwordHash": hash_password(PASSWORD), "firstName": "Ada"}
    )
    login = services_client.post("/auth/login", data={"username": EXISTING.email, "password": PASSWORD})
    assert login.status_code == 200
    services_client.cookies.clear()
    return login.json()["access_token"]


def _user(client):
    return client.portal.call(client.app.state.db[USERS].find_one, {"email": EXISTING.email})


def _me(client, token):
    return client.get("/auth/me", headers={"Authorization": f"Bearer {token}"}).status_code


def _google_sign_in(client, **revokes):
    """Google callback for the existing email, with Redis wrapped as ``_Revokes(**revokes)``."""
    state = _start(client)
    real = client.app.state.redis
    wrapped = _Revokes(real, client.app.state.settings, str(_user(client)["_id"]), **revokes)
    client.app.state.redis = wrapped
    try:
        response = _callback(client, code="existing", state=state)
    finally:
        client.app.state.redis = real
    return response, wrapped


@pytest.mark.usefixtures("google")
def test_link_ends_every_session_and_leaves_no_flag(services_client, account):
    response, wrapped = _google_sign_in(services_client)
    assert response.headers["location"] == "/feed"
    assert wrapped.passes == 2  # before and after the account changes
    user = _user(services_client)
    assert user["googleSub"] == EXISTING.sub and "passwordHash" not in user and REVOKE_PENDING not in user
    assert _me(services_client, account) == 401


@pytest.mark.usefixtures("google")
def test_redis_failing_before_the_link_leaves_the_account_unchanged(services_client, account):
    response, _ = _google_sign_in(services_client, fail_on={1})
    assert response.headers["location"] == FAILED
    user = _user(services_client)
    assert "passwordHash" in user and "googleSub" not in user and REVOKE_PENDING not in user
    # Nothing was removed, so the password and its session are as they were: the owner tries again.
    assert (
        services_client.post("/auth/login", data={"username": EXISTING.email, "password": PASSWORD}).status_code == 200
    )


@pytest.mark.usefixtures("google")
def test_a_login_slipping_in_during_the_link_is_ended_too(services_client, account):
    response, wrapped = _google_sign_in(services_client, slip_in=True)
    assert response.headers["location"] == "/feed"
    assert _me(services_client, wrapped.slipped.access_token) == 401
    assert REVOKE_PENDING not in _user(services_client)


@pytest.mark.usefixtures("google")
def test_redis_failing_after_the_link_is_finished_by_the_next_google_sign_in(services_client, account):
    response, wrapped = _google_sign_in(services_client, slip_in=True, fail_on={2})
    assert response.headers["location"] == FAILED
    user = _user(services_client)
    assert "passwordHash" not in user and user[REVOKE_PENDING] is True  # the account remembers the revoke is owed
    slipped = wrapped.slipped.access_token
    assert _me(services_client, slipped) == 200  # Redis is back, the session is not ended yet...

    response, _ = _google_sign_in(services_client)
    assert response.headers["location"] == "/feed"
    assert _me(services_client, slipped) == 401  # ...until the owner's next Google sign-in
    assert REVOKE_PENDING not in _user(services_client)
    assert services_client.post("/auth/refresh").status_code == 200  # and the owner is signed in


@pytest.mark.usefixtures("google")
def test_no_tokens_while_the_owed_revoke_still_fails(services_client, account):
    _google_sign_in(services_client, slip_in=True, fail_on={2})
    services_client.cookies.clear()

    response, _ = _google_sign_in(services_client, fail_on={1})
    assert response.headers["location"] == FAILED
    assert services_client.cookies.get("refresh_token") is None
    assert _user(services_client)[REVOKE_PENDING] is True
