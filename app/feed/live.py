"""Live feed (S3-04, decision 7): a WebSocket at ``/ws`` that tells a signed-in user about new posts
in their feed, whichever api replica they are connected to.

- The fan-out (S3-02) publishes one small event per feed it writes, on the Redis channel
  ``live:user:{userId}``, in the same pipeline as the ``ZADD``.
- Each api process runs one ``LiveHub``: it subscribes to the channel of every user with a socket
  open on this process, and forwards each event to those sockets. Any replica can publish; the
  replica holding the socket delivers it.
- An event is a nudge, not the post: ``{"type": "feed.post", "postId", "authorId", "createdAt"}``.
  The client reads the post with ``GET /feed?since=<cursor>`` (S3-03). A retried fan-out can send
  the same event twice, so clients deduplicate by ``postId``.
- Pub/sub keeps nothing for a socket that is closed: after a reconnect, or after a
  ``{"type": "resync"}`` (sent when this replica lost Redis for a while), the client catches up with
  ``GET /feed?since=<cursor>``.

Authentication is checked once, at the handshake, like any protected route: a valid, unexpired,
not signed-out access token. Browsers cannot set headers on a WebSocket, so the token travels as a
subprotocol (``bearer.<token>``, next to ``horizon.v1``), never in the URL, which ends up in logs.
Other clients may send ``Authorization: Bearer <token>``.

A refused socket is accepted, then closed at once with a code, before anything is subscribed: a
browser never sees the HTTP status of a refused handshake (only close code 1006), but it reads the
close code. ``4401``: no valid token, or it expired while open (refresh it, reconnect, catch up).
``1013``: this replica cannot reach Redis (retry later).
"""

import asyncio
import json
import logging
import time
from contextlib import suppress
from datetime import UTC, datetime

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from prometheus_client import Counter, Gauge, Histogram
from redis.asyncio import Redis
from redis.asyncio.client import PubSub

from app.auth.tokens import InvalidTokenError, decode_access_token, is_access_token_revoked
from app.core.redis import REDIS_OUTAGE_ERRORS

logger = logging.getLogger(__name__)

PROTOCOL = "horizon.v1"
BEARER_PREFIX = "bearer."
CLOSE_UNAUTHORIZED = 4401  # no valid token, or it expired while the socket was open
CLOSE_UNAVAILABLE = 1013  # "try again later": this replica cannot reach Redis
CLOSE_GOING_AWAY = 1001  # the api is shutting down
SEND_TIMEOUT_SECONDS = 5.0  # a client that does not read for this long is dropped
READ_TIMEOUT_SECONDS = 1.0

LIVE_SOCKETS = Gauge("live_sockets", "Live feed sockets open on this process")
LIVE_HANDSHAKES = Counter("live_handshakes", "Live feed handshakes by result", ["result"])
LIVE_EVENTS = Counter("live_events_sent", "Events written to live feed sockets", ["type"])
# A socket that is slow or gone gets no observation in feed_delivery_seconds: count it here, so the
# SLO readers see the pushes that never landed, not only the fast ones (review of #68).
LIVE_EVENTS_FAILED = Counter(
    "live_events_failed", "Events that could not be written to a live feed socket (slow or gone)", ["type"]
)
# A post saved "in the future" by this replica's clock: the delay is clamped to 0 in the histogram,
# this counter shows the clock skew instead of hiding it.
FEED_DELIVERY_NEGATIVE = Counter(
    "feed_delivery_negative_delays", "Deliveries whose measured delay was negative (clock skew), observed as 0"
)
# S3-05 (#48), the SLI of the 2 s delivery SLO: from the post being saved (its createdAt) to its
# event written to a reader's socket, one observation per socket. The buckets include 2.0.
# createdAt is set by the api and the push is timed on the replica holding the socket: both clocks
# are the cluster's, a skew shows as a negative delay, clamped to 0 and counted in
# feed_delivery_negative_delays_total.
FEED_DELIVERY = Histogram(
    "feed_delivery_seconds",
    "Seconds from a post saved to its push on a reader's live feed socket",
    buckets=(0.05, 0.1, 0.25, 0.5, 1.0, 2.0, 5.0, 10.0, 30.0),
)

router = APIRouter(tags=["feed"])


def live_channel(user_id: str) -> str:
    return f"live:user:{user_id}"


def post_event(post_id: str, author_id: str, created_at: datetime) -> str:
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=UTC)
    return json.dumps(
        {
            "type": "feed.post",
            "postId": post_id,
            "authorId": author_id,
            "createdAt": created_at.astimezone(UTC).isoformat().replace("+00:00", "Z"),
        }
    )


RESYNC = json.dumps({"type": "resync"})


class LiveHub:
    """The sockets open on this process, by user, and the one pub/sub connection that feeds them."""

    def __init__(self, redis: Redis) -> None:
        self._redis = redis
        self._pubsub: PubSub | None = None
        self._reader: asyncio.Task | None = None
        self._sockets: dict[str, set[WebSocket]] = {}
        self._lock = asyncio.Lock()

    @property
    def users(self) -> int:
        return len(self._sockets)

    async def join(self, user_id: str, socket: WebSocket) -> None:
        """Raises a Redis outage error if the user's channel cannot be subscribed."""
        async with self._lock:
            sockets = self._sockets.get(user_id)
            if sockets is None:
                if self._pubsub is None:
                    self._pubsub = self._redis.pubsub(ignore_subscribe_messages=True)
                await self._pubsub.subscribe(live_channel(user_id))
                sockets = self._sockets[user_id] = set()
                if self._reader is None or self._reader.done():
                    self._reader = asyncio.create_task(self._read())
            sockets.add(socket)
        LIVE_SOCKETS.inc()

    async def leave(self, user_id: str, socket: WebSocket) -> None:
        async with self._lock:
            sockets = self._sockets.get(user_id)
            if sockets is None or socket not in sockets:
                return
            sockets.discard(socket)
            LIVE_SOCKETS.dec()
            if not sockets:
                del self._sockets[user_id]
                if self._pubsub is not None:
                    # The reader reconnects and resubscribes the others if Redis is down right now.
                    with suppress(*REDIS_OUTAGE_ERRORS):
                        await self._pubsub.unsubscribe(live_channel(user_id))

    async def _read(self) -> None:
        assert self._pubsub is not None
        lost = False
        while True:
            try:
                message = await self._pubsub.get_message(ignore_subscribe_messages=True, timeout=READ_TIMEOUT_SECONDS)
            except REDIS_OUTAGE_ERRORS as exc:
                if not lost:
                    logger.warning("live feed lost Redis, retrying: %r", exc)
                lost = True
                await asyncio.sleep(READ_TIMEOUT_SECONDS)
                continue
            if lost:
                # Back: the client library resubscribed every channel. Events published meanwhile
                # are gone, so every socket here catches up from its cursor.
                lost = False
                logger.info("live feed reconnected to Redis")
                await self._send_all(RESYNC, "resync")
            if message and message.get("type") == "message":
                user_id = _user_of(message["channel"])
                text = _text(message["data"])
                await self._send(self._sockets.get(user_id, set()), text, "feed.post", _saved_at(text))

    async def _send_all(self, text: str, kind: str) -> None:
        await self._send({s for sockets in self._sockets.values() for s in sockets}, text, kind)

    async def _send(self, sockets: set[WebSocket], text: str, kind: str, saved_at: datetime | None = None) -> None:
        targets = list(sockets)  # join and leave may change the set while we wait
        if not targets:
            return
        results = await asyncio.gather(
            *(asyncio.wait_for(s.send_text(text), SEND_TIMEOUT_SECONDS) for s in targets),
            return_exceptions=True,
        )
        for socket, result in zip(targets, results, strict=True):
            if isinstance(result, BaseException):
                # Slow or gone: closing it ends its endpoint, which leaves the hub.
                LIVE_EVENTS_FAILED.labels(kind).inc()
                with suppress(Exception):
                    await socket.close()
            else:
                LIVE_EVENTS.labels(kind).inc()
                if saved_at is not None:
                    _observe_delivery((datetime.now(UTC) - saved_at).total_seconds())

    async def close(self) -> None:
        if self._reader is not None:
            self._reader.cancel()
            with suppress(asyncio.CancelledError):
                await self._reader
        for sockets in list(self._sockets.values()):
            for socket in list(sockets):
                with suppress(Exception):
                    await socket.close(CLOSE_GOING_AWAY)
        if self._pubsub is not None:
            with suppress(Exception):
                await self._pubsub.aclose()


def _text(data: bytes | str) -> str:
    return data.decode() if isinstance(data, bytes) else data


def _observe_delivery(seconds: float) -> None:
    if seconds < 0:
        FEED_DELIVERY_NEGATIVE.inc()
    FEED_DELIVERY.observe(max(seconds, 0.0))


def _saved_at(event: str) -> datetime | None:
    """When the post of a ``feed.post`` event was saved, or None if the event does not say."""
    try:
        return datetime.fromisoformat(json.loads(event)["createdAt"])
    except (ValueError, KeyError, TypeError):
        return None


def _user_of(channel: bytes | str) -> str:
    return _text(channel).removeprefix("live:user:")


def _offered_token(socket: WebSocket) -> tuple[str | None, bool]:
    """The access token from the subprotocols (browsers) or the Authorization header, and whether
    the client offered ``horizon.v1`` (then the server must answer it)."""
    offered = [p.strip() for p in socket.headers.get("sec-websocket-protocol", "").split(",") if p.strip()]
    token = next((p.removeprefix(BEARER_PREFIX) for p in offered if p.startswith(BEARER_PREFIX)), None)
    if token is None:
        scheme, _, value = socket.headers.get("authorization", "").partition(" ")
        if scheme.lower() == "bearer" and value:
            token = value.strip()
    return token, PROTOCOL in offered


@router.websocket("/ws")
async def live_feed(socket: WebSocket) -> None:
    state = socket.app.state
    token, wants_protocol = _offered_token(socket)
    await socket.accept(subprotocol=PROTOCOL if wants_protocol else None)
    hub: LiveHub = state.live
    try:
        if token is None:
            raise InvalidTokenError
        claims = decode_access_token(token, state.settings)
        if await is_access_token_revoked(state.redis, claims):
            raise InvalidTokenError
        await hub.join(claims.user_id, socket)
    except InvalidTokenError:
        LIVE_HANDSHAKES.labels("unauthorized").inc()
        await socket.close(CLOSE_UNAUTHORIZED)
        return
    except REDIS_OUTAGE_ERRORS:
        LIVE_HANDSHAKES.labels("unavailable").inc()
        await socket.close(CLOSE_UNAVAILABLE)
        return
    LIVE_HANDSHAKES.labels("ok").inc()
    try:
        # Nothing is expected from the client: read only to notice when it leaves.
        async with asyncio.timeout(max(claims.exp - time.time(), 0)):
            while (await socket.receive())["type"] != "websocket.disconnect":
                pass
    except TimeoutError:
        with suppress(Exception):
            await socket.close(CLOSE_UNAUTHORIZED)
    except (WebSocketDisconnect, RuntimeError):
        pass  # RuntimeError: the hub closed a slow socket under us
    finally:
        await hub.leave(claims.user_id, socket)
