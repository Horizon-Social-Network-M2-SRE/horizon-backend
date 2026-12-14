"""Accepting a request marks both users' feeds for a rebuild, so the new connection's earlier posts
appear (asked on #49): the fan-out only brings posts published after the accept."""

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from app.feed.keys import built_key, feed_key
from tests.test_connections_answer import _answer, _metric, ada, ada_asked_alan, alan, grace  # noqa: F401
from tests.test_connections_send import started  # noqa: F401


def _mark_built(client, *user_ids):
    """As the feed read (S3-03) leaves a feed it rebuilt."""

    async def mark():
        for user_id in user_ids:
            await client.app.state.redis.set(built_key(user_id), "1")
            await client.app.state.redis.zadd(feed_key(user_id), {"0" * 24: 1})

    client.portal.call(mark)


def _built(client, user_id):
    return client.portal.call(client.app.state.redis.exists, built_key(user_id)) == 1


def test_accepting_resets_both_feeds(started, ada, alan, grace, ada_asked_alan):  # noqa: F811
    (ada_id, _), (alan_id, alan_headers), (grace_id, _) = ada, alan, grace
    _mark_built(started, ada_id, alan_id, grace_id)
    before = _metric(started, "connections_feed_resets", "ok")

    assert _answer(started, alan_headers, ada_asked_alan, "accept").status_code == 200

    assert not _built(started, ada_id)
    assert not _built(started, alan_id)
    assert _built(started, grace_id)  # someone else's feed is left alone
    # Only the marker goes: the posts already in the feed stay until the rebuild adds the others.
    assert started.portal.call(started.app.state.redis.zcard, feed_key(ada_id)) == 1
    assert _metric(started, "connections_feed_resets", "ok") == before + 1


def test_rejecting_leaves_the_feeds_alone(started, ada, alan, ada_asked_alan):  # noqa: F811
    (ada_id, _), (alan_id, alan_headers) = ada, alan
    _mark_built(started, ada_id, alan_id)

    assert _answer(started, alan_headers, ada_asked_alan, "reject").status_code == 200

    assert _built(started, ada_id)
    assert _built(started, alan_id)


def test_a_refused_accept_leaves_the_feeds_alone(started, ada, alan, ada_asked_alan):  # noqa: F811
    (ada_id, ada_headers), (alan_id, alan_headers) = ada, alan
    assert _answer(started, alan_headers, ada_asked_alan, "accept").status_code == 200
    _mark_built(started, ada_id, alan_id)

    assert _answer(started, alan_headers, ada_asked_alan, "accept").status_code == 409  # already answered
    assert _answer(started, ada_headers, ada_asked_alan, "accept").status_code in (403, 409)

    assert _built(started, ada_id)
    assert _built(started, alan_id)


def test_a_redis_outage_at_the_reset_does_not_fail_the_stored_accept(
    started,  # noqa: F811
    alan,  # noqa: F811
    ada_asked_alan,  # noqa: F811
    monkeypatch,
    caplog,
):
    _, alan_headers = alan
    before = _metric(started, "connections_feed_resets", "error")

    async def down(*keys):
        raise RedisConnectionError("Connection refused")

    # Only the reset fails: the session check before it still reaches Redis.
    monkeypatch.setattr(started.app.state.redis, "delete", down)
    response = _answer(started, alan_headers, ada_asked_alan, "accept")

    assert response.status_code == 200
    assert response.json()["status"] == "accepted"
    assert _metric(started, "connections_feed_resets", "error") == before + 1
    assert "were not reset" in caplog.text


@pytest.mark.parametrize("result", ["ok", "error"])
def test_the_reset_counter_is_exported_from_the_start(started, result):  # noqa: F811
    assert _metric(started, "connections_feed_resets", result) >= 0
