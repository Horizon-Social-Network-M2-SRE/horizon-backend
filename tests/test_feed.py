"""S3-03: GET /feed reads the Redis feed, rebuilds a missing one from MongoDB, and `since` returns
only newer posts. Posts and connections are inserted directly: their routes come with S3-01/S2-05."""

from datetime import UTC, datetime, timedelta

import pytest
from bson import ObjectId

from app.connections.store import CONNECTIONS, ConnectionStatus, pair_key
from app.feed.keys import FEED_TTL_SECONDS, built_key, feed_key, to_score
from app.feed.store import FeedPosition, InvalidCursor
from app.posts.store import POSTS
from tests.test_connections_send import started  # noqa: F401
from tests.test_posts import _link
from tests.test_posts import _post as _post_route

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def _person(first, email):
    return {
        "firstName": first,
        "lastName": "Test",
        "email": email,
        "password": "correct horse battery",
        "userType": "student",
        "major": "Computer Science",
    }


def _sign_up(client, body):
    user_id = client.post("/auth/register", json=body).json()["id"]
    token = client.post("/auth/login", data={"username": body["email"], "password": body["password"]}).json()[
        "access_token"
    ]
    return user_id, {"Authorization": f"Bearer {token}"}


def _call(client, fn, *args, **kwargs):
    return client.portal.call(lambda: fn(*args, **kwargs))


def _connect(client, a, b, status=ConnectionStatus.ACCEPTED):
    doc = {
        "requesterId": ObjectId(a),
        "addresseeId": ObjectId(b),
        "pairKey": pair_key(a, b),
        "status": status,
        "createdAt": T0,
    }
    _call(client, client.app.state.db[CONNECTIONS].insert_one, doc)


def _post(client, author, text, at):
    doc = {"_id": ObjectId(), "authorId": ObjectId(author), "text": text, "createdAt": at}
    _call(client, client.app.state.db[POSTS].insert_one, doc)
    return str(doc["_id"])


def _fan_out(client, reader, post_id, at):
    """What S3-02 does for each connection of the author."""
    _call(client, client.app.state.redis.zadd, feed_key(reader), {post_id: to_score(at)})


def _texts(page):
    return [item["text"] for item in page["items"]]


@pytest.fixture
def people(started):  # noqa: F811 - waits for the startup indexes, so the database is not dropped under them
    services_client = started
    ada = _sign_up(services_client, _person("Ada", "ada@example.com"))
    alan = _sign_up(services_client, _person("Alan", "alan@example.com"))
    eve = _sign_up(services_client, _person("Eve", "eve@example.com"))
    _connect(services_client, ada[0], alan[0])
    return ada, alan, eve


def test_feed_needs_a_token(client):
    assert client.get("/feed").status_code == 401


def test_missing_feed_is_rebuilt_from_mongodb(services_client, people):
    (ada, ada_auth), (alan, _), (eve, _) = people
    _post(services_client, alan, "alan old", T0)
    _post(services_client, ada, "ada own", T0 + timedelta(minutes=1))
    _post(services_client, eve, "eve not connected", T0 + timedelta(minutes=2))
    _post(services_client, alan, "alan new", T0 + timedelta(minutes=3))

    page = services_client.get("/feed", headers=ada_auth).json()

    assert _texts(page) == ["alan new", "ada own", "alan old"]
    assert page["items"][0]["author"]["firstName"] == "Alan"
    assert page["hasMore"] is False
    redis = services_client.app.state.redis
    assert _call(services_client, redis.zcard, feed_key(ada)) == 3
    assert 0 < _call(services_client, redis.ttl, built_key(ada)) <= FEED_TTL_SECONDS


def test_a_post_reaches_a_connection_s_feed_through_the_real_routes(started):  # noqa: F811
    """End to end: POST /posts, the inline fan-out (S3-02), then GET /feed and its since cursor."""
    ada = _sign_up(started, _person("Ada", "ada@example.com"))
    alan = _sign_up(started, _person("Alan", "alan@example.com"))
    _link(started, ada, alan, verb="accept")
    first = _post_route(started, alan[1], "first").json()
    started.portal.call(started.app.state.fanout.drain)
    page = started.get("/feed", headers=ada[1]).json()
    assert [item["id"] for item in page["items"]] == [first["id"]]
    assert page["items"][0] == first  # the same Post shape as /posts

    second = _post_route(started, alan[1], "second").json()
    started.portal.call(started.app.state.fanout.drain)
    caught_up = started.get("/feed", params={"since": page["cursor"]}, headers=ada[1]).json()
    assert [item["id"] for item in caught_up["items"]] == [second["id"]]


def test_pending_and_rejected_connections_are_not_in_the_feed(services_client, people):
    (ada, ada_auth), _, (eve, _) = people
    _connect(services_client, eve, ada, ConnectionStatus.PENDING)
    _post(services_client, eve, "eve pending", T0)
    assert _texts(services_client.get("/feed", headers=ada_auth).json()) == []


def test_empty_feed_is_marked_built_and_not_rebuilt_again(services_client, people):
    (_, ada_auth), (alan, _), _ = people
    before = _rebuilds(services_client)
    assert services_client.get("/feed", headers=ada_auth).json() == {
        "items": [],
        "cursor": None,
        "hasMore": False,
        "older": None,
    }
    # Written to MongoDB without a fan-out: a built feed is served from Redis and does not see it.
    _post(services_client, alan, "missed", T0)
    assert _texts(services_client.get("/feed", headers=ada_auth).json()) == []
    assert _rebuilds(services_client) - before == 1


def test_fan_out_into_an_expired_feed_still_rebuilds_the_rest(services_client, people):
    (ada, ada_auth), (alan, _), _ = people
    _post(services_client, alan, "before expiry", T0)
    new = _post(services_client, alan, "fanned out", T0 + timedelta(minutes=1))
    _fan_out(services_client, ada, new, T0 + timedelta(minutes=1))  # feed:{ada} exists, no :built marker
    assert _texts(services_client.get("/feed", headers=ada_auth).json()) == ["fanned out", "before expiry"]


def test_since_returns_only_newer_posts(services_client, people):
    (ada, ada_auth), (alan, _), _ = people
    _post(services_client, alan, "seen", T0)
    first = services_client.get("/feed", headers=ada_auth).json()

    at = T0 + timedelta(minutes=5)
    _fan_out(services_client, ada, _post(services_client, alan, "while away", at), at)
    caught_up = services_client.get("/feed", params={"since": first["cursor"]}, headers=ada_auth).json()

    assert _texts(caught_up) == ["while away"]
    again = services_client.get("/feed", params={"since": caught_up["cursor"]}, headers=ada_auth).json()
    assert again == {"items": [], "cursor": caught_up["cursor"], "hasMore": False, "older": None}


def test_since_pages_through_many_new_posts_oldest_first(services_client, people):
    (ada, ada_auth), (alan, _), _ = people
    _post(services_client, alan, "seen", T0)
    cursor = services_client.get("/feed", headers=ada_auth).json()["cursor"]
    # Five new posts, two of them in the same millisecond.
    times = [T0 + timedelta(seconds=s) for s in (1, 2, 2, 3, 4)]
    for i, at in enumerate(times):
        _fan_out(services_client, ada, _post(services_client, alan, f"new {i}", at), at)

    seen, has_more = [], True
    while has_more:
        page = services_client.get("/feed", params={"since": cursor, "limit": 2}, headers=ada_auth).json()
        seen += reversed(_texts(page))
        cursor, has_more = page["cursor"], page["hasMore"]

    assert sorted(seen[1:3]) == ["new 1", "new 2"]  # same millisecond: either order, both once
    assert [seen[0], *seen[3:]] == ["new 0", "new 3", "new 4"]


def test_before_pages_back_through_older_posts_newest_first(services_client, people):
    (_, ada_auth), (alan, _), _ = people
    # Five posts, two of them in the same millisecond.
    times = [T0 + timedelta(seconds=s) for s in (1, 2, 2, 3, 4)]
    for i, at in enumerate(times):
        _post(services_client, alan, f"post {i}", at)

    page = services_client.get("/feed", params={"limit": 2}, headers=ada_auth).json()
    seen = _texts(page)
    while page["older"] is not None:
        page = services_client.get("/feed", params={"before": page["older"], "limit": 2}, headers=ada_auth).json()
        seen += _texts(page)

    assert [seen[0], seen[1], seen[4]] == ["post 4", "post 3", "post 0"]
    assert sorted(seen[2:4]) == ["post 1", "post 2"]  # same millisecond: either order, both once
    assert page["hasMore"] is False


def test_older_is_null_only_when_nothing_older_remains(services_client, people):
    (_, ada_auth), (alan, _), _ = people
    _post(services_client, alan, "first", T0)
    _post(services_client, alan, "second", T0 + timedelta(minutes=1))

    two = services_client.get("/feed", params={"limit": 2}, headers=ada_auth).json()
    assert _texts(two) == ["second", "first"]
    assert two["older"] is None  # exactly the whole feed: no empty extra page

    one = services_client.get("/feed", params={"limit": 1}, headers=ada_auth).json()
    assert _texts(one) == ["second"]
    rest = services_client.get("/feed", params={"before": one["older"]}, headers=ada_auth).json()
    assert _texts(rest) == ["first"]
    assert rest["older"] is None


def test_since_pages_carry_no_older_cursor(services_client, people):
    (ada, ada_auth), (alan, _), _ = people
    _post(services_client, alan, "seen", T0)
    _post(services_client, alan, "seen too", T0 + timedelta(seconds=1))
    cursor = services_client.get("/feed", params={"limit": 1}, headers=ada_auth).json()["cursor"]
    at = T0 + timedelta(minutes=5)
    _fan_out(services_client, ada, _post(services_client, alan, "new", at), at)
    assert services_client.get("/feed", params={"since": cursor}, headers=ada_auth).json()["older"] is None


def test_since_and_before_together_are_refused(services_client, people):
    (_, ada_auth), _, _ = people
    cursor = FeedPosition(to_score(T0), str(ObjectId())).encode()
    response = services_client.get("/feed", params={"since": cursor, "before": cursor}, headers=ada_auth)
    assert response.status_code == 422


def test_a_deleted_post_is_skipped(services_client, people):
    (_, ada_auth), (alan, _), _ = people
    gone = _post(services_client, alan, "deleted", T0)
    _post(services_client, alan, "kept", T0 + timedelta(minutes=1))
    services_client.get("/feed", headers=ada_auth)
    _call(services_client, services_client.app.state.db[POSTS].delete_one, {"_id": ObjectId(gone)})
    assert _texts(services_client.get("/feed", headers=ada_auth).json()) == ["kept"]


@pytest.mark.parametrize("name", ["since", "before"])
@pytest.mark.parametrize("cursor", ["nope", "MTIzOmFiYw", FeedPosition(1, "A" * 24).encode()])
def test_cursors_must_come_from_the_feed(services_client, people, name, cursor):
    (_, ada_auth), _, _ = people
    response = services_client.get("/feed", params={name: cursor}, headers=ada_auth)
    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["query", name]


def test_cursor_round_trip():
    position = FeedPosition(to_score(T0), str(ObjectId()))
    assert FeedPosition.decode(position.encode()) == position
    with pytest.raises(InvalidCursor):
        FeedPosition.decode("-1")


def _rebuilds(client):
    for line in client.get("/metrics").text.splitlines():
        if line.startswith('feed_read_total{source="rebuilt"}'):
            return float(line.split()[-1])
    raise AssertionError("feed_read_total{source=rebuilt} not exported")
