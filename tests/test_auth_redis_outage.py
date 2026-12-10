"""Redis down on the auth routes (#25): a 503 with Retry-After, never a 500, and still fail
closed: no token is issued, rotated or accepted, and no session is reported as ended."""

import json
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from bson import ObjectId
from redis.exceptions import ConnectionError as RedisConnectionError

from app.auth.google import GoogleIdentity
from app.auth.security import hash_password
from app.core.redis import create_redis
from app.users.store import USERS

EMAIL, PASSWORD = "ada@example.com", "correct horse battery"
COOKIE = "refresh_token"
UNAVAILABLE = {"detail": "Session check unavailable, try again shortly"}
OPENAPI_FILE = Path(__file__).resolve().parent.parent / "openapi.json"
EXISTING = GoogleIdentity(sub="g-old", email="ada@horizon-university.tn", first_name="Ada", last_name="Lovelace")


@pytest.fixture
def user(services_client):
    services_client.portal.call(
        services_client.app.state.db[USERS].insert_one,
        {"_id": ObjectId(), "email": EMAIL, "passwordHash": hash_password(PASSWORD)},
    )


def _login(client):
    return client.post("/auth/login", data={"username": EMAIL, "password": PASSWORD})


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


@contextmanager
def _redis_refused(client):
    """Like the redis_down fixture, but for a part of a test only."""
    real = client.app.state.redis
    client.app.state.redis = create_redis("redis://127.0.0.1:1/0")
    try:
        yield
    finally:
        client.portal.call(client.app.state.redis.aclose)
        client.app.state.redis = real


def _assert_unavailable(response):
    assert response.status_code == 503
    assert response.json() == UNAVAILABLE
    assert response.headers["retry-after"] == "5"
    assert "set-cookie" not in response.headers  # no token issued, and no cookie cleared


# ---------- login, refresh, logout ----------


@pytest.mark.usefixtures("user", "redis_down")
def test_login_answers_503_and_issues_nothing(services_client):
    _assert_unavailable(_login(services_client))
    assert services_client.cookies.get(COOKIE) is None


@pytest.mark.usefixtures("user")
def test_refresh_answers_503_and_the_cookie_works_once_redis_is_back(services_client):
    """Redis refused the read, so the refresh token was not consumed: the retry signs in."""
    assert _login(services_client).status_code == 200
    with _redis_refused(services_client):
        _assert_unavailable(services_client.post("/auth/refresh"))
    assert services_client.post("/auth/refresh").status_code == 200


@pytest.mark.usefixtures("user")
def test_logout_answers_503_keeps_the_cookie_and_the_retry_ends_the_session(services_client):
    access = _login(services_client).json()["access_token"]
    with _redis_refused(services_client):
        # From the access token, and from the cookie alone: neither can end the session.
        _assert_unavailable(services_client.post("/auth/logout", headers=_auth(access)))
        _assert_unavailable(services_client.post("/auth/logout"))
    assert services_client.cookies.get(COOKIE) is not None  # kept for the retry

    assert services_client.post("/auth/logout", headers=_auth(access)).status_code == 204
    assert services_client.get("/auth/me", headers=_auth(access)).status_code == 401
    assert services_client.post("/auth/refresh").status_code == 401


@pytest.mark.usefixtures("user")
def test_a_signed_in_token_is_not_accepted_without_redis(services_client, request):
    access = _login(services_client).json()["access_token"]
    request.getfixturevalue("redis_down")
    _assert_unavailable(services_client.get("/auth/me", headers=_auth(access)))


def test_the_failure_is_logged_with_the_route(services_client, redis_down, caplog):
    with caplog.at_level("WARNING", logger="app.core.redis"):
        services_client.post("/auth/refresh", headers={"Cookie": f"{COOKIE}=abc"})
    assert any("POST /auth/refresh" in r.getMessage() for r in caplog.records)


# ---------- Google ----------


class FakeGoogle:
    def __init__(self):
        self.nonce = ""

    def authorization_url(self, state, nonce, code_challenge):
        self.nonce = nonce
        return f"https://accounts.google.com/o/oauth2/v2/auth?state={state}"

    async def exchange_code(self, code, code_verifier):
        return code

    async def verify_id_token(self, id_token, nonce):
        return EXISTING


@pytest.fixture
def google(services_client):
    services_client.app.state.google = FakeGoogle()


def _start(client):
    response = client.get("/auth/google/start", follow_redirects=False)
    assert response.status_code == 302
    return parse_qs(urlparse(response.headers["location"]).query)["state"][0]


@pytest.mark.usefixtures("google", "redis_down")
def test_google_start_goes_back_to_sign_in(services_client):
    """A browser navigation, not an API call: back to /login with the "try again" reason."""
    response = services_client.get("/auth/google/start", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/login?error=google_failed"
    assert services_client.cookies.get("google_state") is None


@pytest.mark.usefixtures("google")
def test_google_callback_goes_back_to_sign_in(services_client, request):
    state = _start(services_client)
    request.getfixturevalue("redis_down")
    response = services_client.get(
        "/auth/google/callback", params={"code": "existing", "state": state}, follow_redirects=False
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/login?error=google_failed"
    assert services_client.cookies.get(COOKIE) is None


class _ScanFails:
    """Redis that answers everything but SCAN: stands for Redis dying in the middle of the callback,
    when the link starts ending the old sessions (more cases in test_google_link.py)."""

    def __init__(self, real):
        self._real = real

    def __getattr__(self, name):
        return getattr(self._real, name)

    async def scan_iter(self, *args, **kwargs):
        raise RedisConnectionError("Redis went away")
        yield  # an async generator, like the real one


@pytest.mark.usefixtures("google")
def test_link_by_email_keeps_the_password_when_old_sessions_cannot_be_ended(services_client):
    """The password is only dropped if the sessions opened with it can be ended right after."""
    db = services_client.app.state.db
    services_client.portal.call(
        db[USERS].insert_one, {"email": EXISTING.email, "passwordHash": hash_password(PASSWORD), "firstName": "Ada"}
    )
    old = services_client.post("/auth/login", data={"username": EXISTING.email, "password": PASSWORD})
    old_access = old.json()["access_token"]
    state = _start(services_client)

    real = services_client.app.state.redis
    services_client.app.state.redis = _ScanFails(real)
    try:
        response = services_client.get(
            "/auth/google/callback", params={"code": "existing", "state": state}, follow_redirects=False
        )
    finally:
        services_client.app.state.redis = real
    assert response.headers["location"] == "/login?error=google_failed"

    user = services_client.portal.call(db[USERS].find_one, {"email": EXISTING.email})
    assert "passwordHash" in user and "googleSub" not in user  # nothing changed
    assert services_client.get("/auth/me", headers=_auth(old_access)).status_code == 200


@pytest.mark.parametrize("method", ["GET", "POST"])
def test_google_signup_answers_503(services_client, redis_down, method):
    body = {"firstName": "Ada", "lastName": "Lovelace", "userType": "student", "major": "SRE"}
    response = services_client.request(
        method, "/auth/google/signup", json=body if method == "POST" else None, headers={"Cookie": "google_signup=x"}
    )
    _assert_unavailable(response)


# ---------- contract ----------

REDIS_ROUTES = [
    ("post", "/auth/login"),
    ("post", "/auth/refresh"),
    ("post", "/auth/logout"),
    ("get", "/auth/me"),
    ("get", "/auth/google/signup"),
    ("post", "/auth/google/signup"),
]


@pytest.mark.parametrize(("method", "path"), REDIS_ROUTES)
def test_the_503_is_in_the_contract(method, path):
    responses = json.loads(OPENAPI_FILE.read_text(encoding="utf-8"))["paths"][path][method]["responses"]
    assert responses["503"]["content"]["application/json"]["schema"] == {"$ref": "#/components/schemas/ErrorResponse"}
