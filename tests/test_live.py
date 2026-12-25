"""S3-04: /ws pushes a new post of a connection to the reader's open sockets, on any api replica."""

import json
import time
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from prometheus_client import REGISTRY
from starlette.websockets import WebSocketDisconnect

from app.auth.tokens import create_access_token, decode_access_token
from app.feed.events import LIVE_EVENT, FeedPostEvent, ResyncEvent
from app.feed.keys import feed_key
from app.feed.live import (
    CLOSE_UNAUTHORIZED,
    CLOSE_UNAVAILABLE,
    PROTOCOL,
    _observe_delivery,
    _saved_at,
    live_channel,
    post_event,
)
from app.main import create_app
from tests.conftest import wait_until_ready
from tests.test_connections_send import started  # noqa: F401
from tests.test_fanout import _drain, ada, alan, grace  # noqa: F401
from tests.test_posts import _link, _post


def _token(headers):
    return headers["Authorization"].removeprefix("Bearer ")


def _connect(client, headers):
    """Opens /ws as a browser does: the token as a subprotocol, next to horizon.v1."""
    return client.websocket_connect("/ws", subprotocols=[PROTOCOL, f"bearer.{_token(headers)}"])


def _event(text):
    """A message as its contract model (S3-09), which must describe all of it: no unknown field."""
    event = LIVE_EVENT.validate_json(text)
    assert event.model_dump(mode="json", by_alias=True) == json.loads(text)
    return event


def _wait_subscribed(client, user_id, subscribers=1):
    """Waits until Redis counts ``subscribers`` api processes on the user's channel: the socket is
    accepted before its token is checked and its channel subscribed."""

    def count():
        return client.portal.call(lambda: client.app.state.redis.pubsub_numsub(live_channel(user_id)))[0][1]

    assert wait_until_ready(lambda: count() == subscribers, wait=5, retry=0.02), count()


def test_a_connection_gets_the_post_live(started, ada, alan):  # noqa: F811
    _link(started, ada, alan, "accept")
    (ada_id, ada_headers), (alan_id, alan_headers) = ada, alan
    with _connect(started, alan_headers) as socket:
        assert socket.accepted_subprotocol == PROTOCOL
        _wait_subscribed(started, alan_id)
        post_id = _post(started, ada_headers).json()["id"]
        _drain(started)
        text = socket.receive_text()
    event = _event(text)
    assert isinstance(event, FeedPostEvent)
    assert event.post_id == post_id
    assert event.author_id == ada_id
    assert json.loads(text)["createdAt"].endswith("Z")


def _delivery(suffix, **labels):
    return REGISTRY.get_sample_value(f"feed_delivery_seconds_{suffix}", labels) or 0


def test_delivery_time_is_observed_once_per_socket_push(started, ada, alan):  # noqa: F811
    """S3-05: feed_delivery_seconds gets one observation per push, and a local push lands under 2 s."""
    _link(started, ada, alan, "accept")
    (_ada_id, ada_headers), (alan_id, alan_headers) = ada, alan
    count, fast = _delivery("count"), _delivery("bucket", le="2.0")
    with _connect(started, alan_headers) as socket:
        _wait_subscribed(started, alan_id)
        _post(started, ada_headers)
        _drain(started)
        socket.receive_text()
    assert _delivery("count") == count + 1
    assert _delivery("bucket", le="2.0") == fast + 1


@pytest.mark.parametrize(
    "event",
    [
        '{"type": "feed.post", "postId": "p"}',  # no createdAt
        '{"type": "feed.post", "createdAt": "yesterday"}',  # not a date
        '{"type": "feed.post", "createdAt": null}',  # not a string
        '["feed.post"]',  # not an object
    ],
)
def test_an_event_without_a_usable_created_at_is_not_timed(event):
    """No createdAt we can read means no observation, never a crash of the hub."""
    assert _saved_at(event) is None


def test_created_at_with_a_z_is_read_as_utc():
    assert _saved_at('{"createdAt": "2026-12-24T21:00:00.123Z"}') == datetime(2026, 12, 24, 21, 0, 0, 123000, UTC)


def test_a_negative_delay_is_observed_as_zero_and_counted():
    negative = REGISTRY.get_sample_value("feed_delivery_negative_delays_total") or 0
    zero_bucket = _delivery("bucket", le="0.05")
    _observe_delivery(-0.3)
    assert REGISTRY.get_sample_value("feed_delivery_negative_delays_total") == negative + 1
    assert _delivery("bucket", le="0.05") == zero_bucket + 1


def test_the_author_gets_their_own_post(started, ada):  # noqa: F811
    ada_id, headers = ada
    with _connect(started, headers) as socket:
        _wait_subscribed(started, ada_id)
        post_id = _post(started, headers).json()["id"]
        _drain(started)
        assert json.loads(socket.receive_text())["postId"] == post_id


def test_the_event_comes_after_the_feed_write(started, ada, alan):  # noqa: F811
    """A client that reads its Redis feed on the event finds the post there."""
    _link(started, ada, alan, "accept")
    (_, ada_headers), (alan_id, alan_headers) = ada, alan
    with _connect(started, alan_headers) as socket:
        _wait_subscribed(started, alan_id)
        _post(started, ada_headers)
        _drain(started)
        post_id = json.loads(socket.receive_text())["postId"]
    members = started.portal.call(lambda: started.app.state.redis.zrange(feed_key(alan_id), 0, -1))
    assert post_id in members


@pytest.mark.parametrize("verb", [None, "reject"])
def test_a_link_that_is_not_accepted_gets_nothing(started, ada, alan, verb):  # noqa: F811
    _link(started, ada, alan, verb)
    (ada_id, ada_headers), (alan_id, alan_headers) = ada, alan
    with _connect(started, alan_headers) as alan_socket, _connect(started, ada_headers) as ada_socket:
        _wait_subscribed(started, alan_id)
        _wait_subscribed(started, ada_id)
        _post(started, ada_headers)
        _drain(started)
        # Ada's own event arrives; had Alan's been published, it would have been sent before it.
        ada_socket.receive_text()
        published = started.portal.call(lambda: started.app.state.redis.publish(live_channel(alan_id), "marker"))
        assert published == 1
        assert alan_socket.receive_text() == "marker"


def test_every_socket_of_the_user_gets_the_event(started, ada):  # noqa: F811
    ada_id, headers = ada
    with _connect(started, headers) as first, started.websocket_connect("/ws", headers=headers) as second:
        _wait_subscribed(started, ada_id)  # one subscription per process, whatever the sockets
        post_id = _post(started, headers).json()["id"]
        _drain(started)
        assert json.loads(first.receive_text())["postId"] == post_id
        assert json.loads(second.receive_text())["postId"] == post_id


def test_any_replica_notifies_any_connected_client(started, settings, ada, alan):  # noqa: F811
    """Acceptance criterion of the card: the post goes through replica A, the socket is on replica B."""
    _link(started, ada, alan, "accept")
    (_, ada_headers), (alan_id, alan_headers) = ada, alan
    replica_b = TestClient(create_app(settings), base_url="https://testserver")
    with replica_b, _connect(replica_b, alan_headers) as socket:
        _wait_subscribed(replica_b, alan_id)
        post_id = _post(started, ada_headers).json()["id"]
        _drain(started)
        assert json.loads(socket.receive_text())["postId"] == post_id


def test_the_channel_is_left_when_the_last_socket_closes(started, ada):  # noqa: F811
    ada_id, headers = ada
    with _connect(started, headers):
        _wait_subscribed(started, ada_id)
    # The endpoint leaves the hub after the client is gone, so poll briefly.
    assert wait_until_ready(lambda: started.app.state.live.users == 0, wait=5, retry=0.05)
    _wait_subscribed(started, ada_id, subscribers=0)


def test_the_authorization_header_also_works(started, ada):  # noqa: F811
    ada_id, headers = ada
    with started.websocket_connect("/ws", headers=headers) as socket:
        assert socket.accepted_subprotocol is None
        _wait_subscribed(started, ada_id)


def _close_code(socket):
    """The code the server closed the socket with, before sending anything."""
    with pytest.raises(WebSocketDisconnect) as closed:
        socket.receive_text()
    return closed.value.code


@pytest.mark.parametrize("protocols", [None, [PROTOCOL], [PROTOCOL, "bearer.not-a-jwt"]])
def test_a_socket_without_a_valid_token_is_closed_with_4401(started, protocols):  # noqa: F811
    with started.websocket_connect("/ws", subprotocols=protocols) as socket:
        assert _close_code(socket) == CLOSE_UNAUTHORIZED
    assert started.app.state.live.users == 0


def test_a_signed_out_token_is_closed_with_4401(started, ada):  # noqa: F811
    ada_id, headers = ada
    assert started.post("/auth/logout", headers=headers).status_code == 204
    with _connect(started, headers) as socket:
        assert _close_code(socket) == CLOSE_UNAUTHORIZED
    _wait_subscribed(started, ada_id, subscribers=0)


def test_a_socket_is_closed_with_1013_when_redis_is_down(started, ada, redis_down):  # noqa: F811
    _, headers = ada
    with _connect(started, headers) as socket:
        assert _close_code(socket) == CLOSE_UNAVAILABLE


def test_the_socket_closes_when_the_token_expires(started, ada):  # noqa: F811
    ada_id, headers = ada
    settings = started.app.state.settings
    claims = decode_access_token(_token(headers), settings)
    # Issued long enough ago that it expires one second from now, in the same live session.
    issued = time.time() + 1 - settings.access_token_ttl_seconds
    short = create_access_token(ada_id, claims.session_id, settings, now=issued)
    with (
        started.websocket_connect("/ws", subprotocols=[PROTOCOL, f"bearer.{short}"]) as socket,
        pytest.raises(WebSocketDisconnect) as closed,
    ):
        socket.receive_text()
    assert closed.value.code == CLOSE_UNAUTHORIZED


def test_post_event_is_utc_with_a_z():
    event = json.loads(post_event("a" * 24, "b" * 24, datetime(2026, 12, 14, 10, 0, 0, 123000)))
    assert event == {
        "type": "feed.post",
        "postId": "a" * 24,
        "authorId": "b" * 24,
        "createdAt": "2026-12-14T10:00:00.123000Z",
    }


def test_a_replica_that_lost_redis_asks_its_sockets_to_resync(started, ada):  # noqa: F811
    """Events published while the pub/sub connection was down are gone: the client catches up."""
    ada_id, headers = ada
    redis = started.app.state.redis
    with _connect(started, headers) as socket:
        _wait_subscribed(started, ada_id)
        killed = started.portal.call(lambda: redis.execute_command("CLIENT", "KILL", "TYPE", "pubsub"))
        assert killed == 1
        text = socket.receive_text()
        assert json.loads(text) == {"type": "resync"}
        assert isinstance(_event(text), ResyncEvent)
        # Subscribed again: new posts flow as before.
        _wait_subscribed(started, ada_id)
        post_id = _post(started, headers).json()["id"]
        _drain(started)
        assert json.loads(socket.receive_text())["postId"] == post_id
