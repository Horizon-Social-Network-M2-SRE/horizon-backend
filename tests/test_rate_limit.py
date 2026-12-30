"""S3-10: excess requests on auth and post endpoints answered with 429 (Redis counters)."""

import json

import pytest
from fastapi.testclient import TestClient
from prometheus_client import REGISTRY

from app.core.ratelimit import retry_after
from app.core.redis import create_redis
from app.export_openapi import OPENAPI_FILE
from app.main import create_app
from tests.conftest import REQUIRE_SERVICES, SERVICES_MESSAGE, wait_until_ready
from tests.test_google import FakeGoogle, _callback, _start
from tests.test_profiles import STUDENT, _sign_up


def _tight_client(settings, **overrides):
    """A fresh app with its own rate-limit settings, independent of ``client``/``services_client``
    (which keep the defaults for every other test): small enough limits that a handful of requests
    reaches them."""
    tight = settings.model_copy(update={"rate_limit_window_seconds": 60, **overrides})
    app = create_app(tight)
    client = TestClient(app, base_url="https://testserver")
    client.__enter__()
    return client


@pytest.fixture
def auth_client(settings):
    """Auth limited to 3 per window; posts left high so a sign-up (register + login) never trips it."""
    client = _tight_client(settings, rate_limit_auth_per_window=3, rate_limit_posts_per_window=100)
    if not wait_until_ready(lambda: client.get("/health/ready").status_code == 200):
        client.__exit__(None, None, None)
        if REQUIRE_SERVICES:
            pytest.fail(SERVICES_MESSAGE)
        pytest.skip(SERVICES_MESSAGE)
    yield client
    client.portal.call(client.app.state.redis.flushdb)
    client.portal.call(client.app.state.mongo.drop_database, client.app.state.db.name)
    client.__exit__(None, None, None)


@pytest.fixture
def posts_client(settings):
    """Posting limited to 2 per window; auth left high so signing up two users never trips it."""
    client = _tight_client(settings, rate_limit_auth_per_window=100, rate_limit_posts_per_window=2)
    if not wait_until_ready(lambda: client.get("/health/ready").status_code == 200):
        client.__exit__(None, None, None)
        if REQUIRE_SERVICES:
            pytest.fail(SERVICES_MESSAGE)
        pytest.skip(SERVICES_MESSAGE)
    yield client
    client.portal.call(client.app.state.redis.flushdb)
    client.portal.call(client.app.state.mongo.drop_database, client.app.state.db.name)
    client.__exit__(None, None, None)


def test_excess_register_attempts_answer_429(auth_client):
    for i in range(3):
        response = auth_client.post("/auth/register", json={**STUDENT, "email": f"ada{i}@example.com"})
        assert response.status_code == 201
    response = auth_client.post("/auth/register", json={**STUDENT, "email": "ada-over@example.com"})
    assert response.status_code == 429
    assert 1 <= int(response.headers["Retry-After"]) <= 60
    assert set(response.json()) == {"detail"}


def test_register_and_login_share_one_budget_per_client(auth_client):
    """S3-10: login and register key by client IP, not by route, so they share one window."""
    auth_client.post("/auth/register", json={**STUDENT, "email": "shared1@example.com"})
    auth_client.post("/auth/register", json={**STUDENT, "email": "shared2@example.com"})
    # third hit of the shared budget: still allowed (a wrong password, not a rate limit)
    response = auth_client.post("/auth/login", data={"username": "nobody@example.com", "password": "x"})
    assert response.status_code == 401
    # fourth hit: over the budget of 3
    response = auth_client.post("/auth/login", data={"username": "nobody@example.com", "password": "x"})
    assert response.status_code == 429


def test_rate_limit_rejection_is_counted(auth_client):
    for i in range(3):
        auth_client.post("/auth/register", json={**STUDENT, "email": f"bob{i}@example.com"})
    before = REGISTRY.get_sample_value("rate_limit_rejections_total", {"route": "auth"}) or 0
    auth_client.post("/auth/register", json={**STUDENT, "email": "bob-over@example.com"})
    after = REGISTRY.get_sample_value("rate_limit_rejections_total", {"route": "auth"})
    assert after == before + 1


def test_posts_rate_limit_is_separate_per_user(posts_client):
    _ada_id, ada_headers = _sign_up(posts_client, STUDENT)
    _bob_id, bob_headers = _sign_up(posts_client, {**STUDENT, "email": "bob@example.com"})
    assert posts_client.post("/posts", json={"text": "one"}, headers=ada_headers).status_code == 201
    assert posts_client.post("/posts", json={"text": "two"}, headers=ada_headers).status_code == 201
    response = posts_client.post("/posts", json={"text": "three"}, headers=ada_headers)
    assert response.status_code == 429
    assert 1 <= int(response.headers["Retry-After"]) <= 60
    # bob's own, untouched budget: his posts still go through
    assert posts_client.post("/posts", json={"text": "hi"}, headers=bob_headers).status_code == 201


@pytest.mark.parametrize(
    ("now", "expected"),
    [(1_800_000_000, 60), (1_800_000_001, 59), (1_800_000_055, 5), (1_800_000_059, 1)],
)
def test_retry_after_is_the_time_left_in_the_window(now, expected):
    """The window is fixed on multiples of its length: wait until it ends, never longer, never 0."""
    assert 1_800_000_000 % 60 == 0
    assert retry_after(now, 60) == expected


@pytest.mark.parametrize(
    ("method", "path"),
    [("post", "/auth/login"), ("post", "/auth/register"), ("post", "/auth/google/signup"), ("post", "/posts")],
)
def test_429_is_in_the_contract(method, path):
    paths = json.loads(OPENAPI_FILE.read_text(encoding="utf-8"))["paths"]
    error = paths[path][method]["responses"]["429"]
    assert error["content"]["application/json"]["schema"] == {"$ref": "#/components/schemas/ErrorResponse"}


@pytest.mark.parametrize("path", ["/auth/register", "/auth/login"])
def test_redis_down_on_rate_limited_auth_routes_answers_503(auth_client, path):
    """Fail closed: the limiter cannot count, so the route refuses instead of granting unlimited requests."""
    real = auth_client.app.state.redis
    auth_client.app.state.redis = create_redis("redis://127.0.0.1:1/0")
    try:
        body = (
            {"json": {**STUDENT, "email": "down@example.com"}}
            if "register" in path
            else {"data": {"username": "down@example.com", "password": "x"}}
        )
        response = auth_client.post(path, **body)
    finally:
        auth_client.portal.call(auth_client.app.state.redis.aclose)
        auth_client.app.state.redis = real
    assert response.status_code == 503
    assert "Retry-After" in response.headers


def test_redis_down_on_posting_answers_503(posts_client):
    _id, headers = _sign_up(posts_client, STUDENT)
    real = posts_client.app.state.redis
    posts_client.app.state.redis = create_redis("redis://127.0.0.1:1/0")
    try:
        response = posts_client.post("/posts", json={"text": "hi"}, headers=headers)
    finally:
        posts_client.portal.call(posts_client.app.state.redis.aclose)
        posts_client.app.state.redis = real
    assert response.status_code == 503


# ---------- Google (#85) ----------

GOOGLE_SIGNUP = {"firstName": "Nour", "lastName": "Saidi", "userType": "student", "major": "SRE"}


@pytest.fixture
def google_client(auth_client):
    """Auth limited to 3 per window (auth_client), starting a Google sign-in to 5, a fake Google, and
    one long window so that no test crosses a boundary."""
    auth_client.app.state.google = FakeGoogle()
    settings = auth_client.app.state.settings
    settings.rate_limit_google_per_window = 5
    settings.rate_limit_window_seconds = 86_400
    return auth_client


def _login(client):
    return client.post("/auth/login", data={"username": "nobody@example.com", "password": "x"})


def _keys(client, pattern):
    return client.portal.call(client.app.state.redis.keys, pattern)


def test_google_signup_shares_the_auth_budget(google_client):
    assert _callback(google_client, code="new", state=_start(google_client)).headers["location"] == "/register/google"
    for _ in range(3):
        assert _login(google_client).status_code == 401
    refused = google_client.post("/auth/google/signup", json=GOOGLE_SIGNUP)
    assert refused.status_code == 429
    assert refused.json() == {"detail": "Too many requests, try again later"}
    assert int(refused.headers["Retry-After"]) >= 1

    # Nothing was created and the pending sign-up is kept: the same form works in the next window.
    google_client.portal.call(google_client.app.state.redis.delete, *_keys(google_client, "ratelimit:auth:*"))
    assert google_client.post("/auth/google/signup", json=GOOGLE_SIGNUP).status_code == 201


def test_google_signup_attempts_count_for_register_and_login(google_client):
    for _ in range(3):
        assert google_client.post("/auth/google/signup", json=GOOGLE_SIGNUP).status_code == 404
    assert _login(google_client).status_code == 429


def test_google_sign_in_does_not_use_the_auth_budget(google_client):
    _callback(google_client, code="new", state=_start(google_client))
    assert google_client.post("/auth/google/signup", json=GOOGLE_SIGNUP).status_code == 201
    for _ in range(4):  # more than the auth budget of 3
        response = _callback(google_client, code="new", state=_start(google_client))
        assert response.headers["location"] == "/feed"
    assert _login(google_client).status_code == 401  # second hit of the auth budget, after the sign-up


def test_excess_google_starts_go_back_to_sign_in(google_client):
    def rejected():
        return REGISTRY.get_sample_value("rate_limit_rejections_total", {"route": "google"}) or 0

    states = [_start(google_client) for _ in range(5)]
    before = rejected()
    response = google_client.get("/auth/google/start", follow_redirects=False)
    assert response.status_code == 303  # a page for a person, not a JSON 429
    assert response.headers["location"] == "/login?error=google_failed"
    assert rejected() == before + 1
    assert len(_keys(google_client, "auth:google:state:*")) == len(states)  # nothing stored for it


def test_a_started_google_sign_in_can_finish_past_the_limit(google_client):
    state = [_start(google_client) for _ in range(5)][-1]
    # Someone else behind the same address goes over the limit; this browser keeps its own cookie.
    google_client.get("/auth/google/start", headers={"Cookie": "google_state=other"}, follow_redirects=False)
    google_client.cookies.set("google_state", state, domain="testserver.local", path="/auth/google")
    response = _callback(google_client, code="new", state=state)
    assert response.headers["location"] == "/register/google"
