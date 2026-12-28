"""S3-02: a new post is added to the Redis feed of its author and of the author's accepted connections."""

import asyncio
import time

import pytest
from bson import ObjectId
from prometheus_client import REGISTRY
from pymongo.errors import AutoReconnect
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

from app import worker
from app.feed import fanout
from app.feed.fanout import FANOUT_TASK, CeleryFanOut, InlineFanOut, fan_out_post
from app.feed.keys import FEED_MAX_POSTS, FEED_TTL_SECONDS, feed_key, to_score
from app.posts.store import POSTS
from tests.test_connections_answer import STAFF
from tests.test_connections_send import started  # noqa: F401
from tests.test_posts import _link, _post, _stored
from tests.test_profiles import STUDENT, TEACHER, _sign_up

OTHER_TEACHER = {**TEACHER, "firstName": "Edsger", "lastName": "Dijkstra", "email": "edsger@example.com"}


@pytest.fixture
def ada(started):  # noqa: F811
    return _sign_up(started, STUDENT)


@pytest.fixture
def alan(started):  # noqa: F811
    return _sign_up(started, TEACHER)


@pytest.fixture
def grace(started):  # noqa: F811
    return _sign_up(started, STAFF)


@pytest.fixture
def edsger(started):  # noqa: F811
    return _sign_up(started, OTHER_TEACHER)


def _drain(client):
    """Waits for the inline fan-outs started by the requests so far."""
    client.portal.call(client.app.state.fanout.drain)


def _feed(client, user_id):
    """The feed as (post id, score) pairs, oldest first."""
    return client.portal.call(lambda: client.app.state.redis.zrange(feed_key(user_id), 0, -1, withscores=True))


def _ttl(client, user_id):
    return client.portal.call(client.app.state.redis.ttl, feed_key(user_id))


def _run(client, post_id):
    """Runs the fan-out directly, as the worker does."""
    state = client.app.state
    return client.portal.call(fan_out_post, state.db, state.redis, post_id)


def _runs(result):
    return REGISTRY.get_sample_value("feed_fanout_runs_total", {"result": result}) or 0


def test_the_api_runs_the_fan_out_inline_by_default(started):  # noqa: F811
    assert isinstance(started.app.state.fanout, InlineFanOut)


def test_a_post_reaches_its_author_and_accepted_connections(started, ada, alan, grace, edsger):  # noqa: F811
    _link(started, ada, alan, verb="accept")
    _link(started, edsger, ada, verb="accept")  # accepted whoever asked
    _link(started, ada, grace)  # pending
    post = _post(started, ada[1]).json()
    _drain(started)

    score = to_score(_stored(started, post["id"])["createdAt"])
    for user_id, _ in (ada, alan, edsger):
        assert _feed(started, user_id) == [(post["id"], score)]
    assert _feed(started, grace[0]) == []


def test_a_rejected_link_gets_nothing(started, ada, alan):  # noqa: F811
    _link(started, ada, alan, verb="reject")
    _post(started, ada[1])
    _drain(started)
    assert _feed(started, alan[0]) == []


def test_the_feeds_keep_the_newest_500(started, ada, alan):  # noqa: F811
    _link(started, ada, alan, verb="accept")
    older = {str(ObjectId()): score for score in range(1, FEED_MAX_POSTS + 1)}
    started.portal.call(started.app.state.redis.zadd, feed_key(alan[0]), older)

    post_id = _post(started, ada[1]).json()["id"]
    _drain(started)

    feed = _feed(started, alan[0])
    assert len(feed) == FEED_MAX_POSTS
    assert feed[-1][0] == post_id  # the new post is the newest
    assert min(score for _, score in feed) == 2  # the oldest one was trimmed


def test_running_it_twice_leaves_one_entry(started, ada, alan):  # noqa: F811
    _link(started, ada, alan, verb="accept")
    post_id = _post(started, ada[1]).json()["id"]
    _drain(started)
    assert _run(started, post_id) == 2  # retried: the author and alan again
    assert [member for member, _ in _feed(started, alan[0])] == [post_id]


def test_a_deleted_post_is_not_fanned_out(started, ada):  # noqa: F811
    post_id = _post(started, ada[1]).json()["id"]
    _drain(started)
    started.portal.call(started.app.state.redis.delete, feed_key(ada[0]))
    started.portal.call(started.app.state.db[POSTS].delete_one, {"_id": ObjectId(post_id)})
    assert _run(started, post_id) is None
    assert _feed(started, ada[0]) == []


def test_a_new_feed_expires_and_an_active_one_keeps_its_ttl(started, ada, alan):  # noqa: F811
    _link(started, ada, alan, verb="accept")
    # alan read his feed recently: the read path gave it its own TTL.
    started.portal.call(started.app.state.redis.zadd, feed_key(alan[0]), {str(ObjectId()): 1})
    started.portal.call(started.app.state.redis.expire, feed_key(alan[0]), 100)
    _post(started, ada[1])
    _drain(started)
    assert FEED_TTL_SECONDS - 60 < _ttl(started, ada[0]) <= FEED_TTL_SECONDS  # created by the fan-out
    assert _ttl(started, alan[0]) <= 100  # left alone


def test_many_connections_are_written_in_batches(started, ada, alan, grace, edsger, monkeypatch):  # noqa: F811
    monkeypatch.setattr(fanout, "FANOUT_BATCH", 2)
    for other in (alan, grace, edsger):
        _link(started, ada, other, verb="accept")
    post_id = _post(started, ada[1]).json()["id"]
    _drain(started)
    for user_id, _ in (ada, alan, grace, edsger):
        assert [member for member, _ in _feed(started, user_id)] == [post_id]


def test_a_fan_out_is_counted(started, ada, alan):  # noqa: F811
    _link(started, ada, alan, verb="accept")
    before = _runs("ok")
    _post(started, ada[1])
    _drain(started)
    assert _runs("ok") == before + 1


def test_a_failed_fan_out_is_counted_and_the_post_is_kept(started, ada, monkeypatch):  # noqa: F811
    async def broken(*_):
        raise RuntimeError("boom")

    monkeypatch.setattr(fanout, "fan_out_post", broken)
    before = _runs("error")
    response = _post(started, ada[1])
    _drain(started)
    assert response.status_code == 201
    assert _stored(started, response.json()["id"]) is not None
    assert _runs("error") == before + 1


def test_a_post_that_cannot_be_queued_is_still_created(started, ada):  # noqa: F811
    class BrokerDown:
        async def send(self, post_id):
            raise ConnectionError("broker down")

        async def close(self):
            pass

    real = started.app.state.fanout
    started.app.state.fanout = BrokerDown()
    before = REGISTRY.get_sample_value("feed_fanout_not_queued_total") or 0
    try:
        response = _post(started, ada[1])
    finally:
        started.app.state.fanout = real
    assert response.status_code == 201
    assert _stored(started, response.json()["id"]) is not None
    assert REGISTRY.get_sample_value("feed_fanout_not_queued_total") == before + 1


# ---------- celery mode ----------


def test_celery_mode_queues_the_post_id(monkeypatch):
    sent = []
    queue = CeleryFanOut("redis://127.0.0.1:1/0")
    monkeypatch.setattr(queue._celery, "send_task", lambda name, args, retry: sent.append((name, args, retry)))
    asyncio.run(queue.send("6b0b8e4c90f036645dc31e47"))
    assert sent == [(FANOUT_TASK, ["6b0b8e4c90f036645dc31e47"], False)]


def test_celery_mode_with_the_broker_down_fails_fast():
    queue = CeleryFanOut("redis://127.0.0.1:1/0")
    start = time.monotonic()
    with pytest.raises(Exception):  # noqa: B017 - kombu's exact error class is not ours to pin
        asyncio.run(queue.send("6b0b8e4c90f036645dc31e47"))
    assert time.monotonic() - start < 10


def test_the_worker_task_fans_out(started, settings, ada, alan, monkeypatch):  # noqa: F811
    _link(started, ada, alan, verb="accept")
    real = started.app.state.fanout

    class Recorder:
        def __init__(self):
            self.ids = []

        async def send(self, post_id):
            self.ids.append(post_id)

        async def close(self):
            pass

    recorder = started.app.state.fanout = Recorder()
    try:
        post_id = _post(started, ada[1]).json()["id"]
    finally:
        started.app.state.fanout = real
    assert recorder.ids == [post_id]
    assert _feed(started, alan[0]) == []  # queued, not run yet

    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    try:
        assert worker.fan_out.run(post_id) == 2  # the task body, as the worker runs it
    finally:
        worker.close()
    assert [member for member, _ in _feed(started, alan[0])] == [post_id]


# ---------- what the worker retries, and what counts as lost (#63) ----------


def _flaky(monkeypatch, *errors):
    """The task body raises ``errors`` one per attempt, then succeeds. Returns the attempt count."""
    attempts = []

    async def body(post_id):
        attempts.append(post_id)
        if len(attempts) <= len(errors):
            raise errors[len(attempts) - 1]
        return 2

    monkeypatch.setattr(worker, "_fan_out", body)
    return attempts


def _run_task(post_id="6b0b8e4c90f036645dc31e47"):
    """Runs the task as the worker does, retries included (eagerly, without the countdown)."""
    try:
        return worker.fan_out.apply(args=[post_id]).get()  # get() raises the final error
    finally:
        worker.close()


@pytest.mark.parametrize(
    "outage", [RedisConnectionError("refused"), RedisTimeoutError("timeout"), AutoReconnect("primary stepped down")]
)
def test_an_outage_is_retried_until_it_passes(monkeypatch, outage):
    attempts = _flaky(monkeypatch, outage, outage)
    before = _runs("gave_up")
    assert _run_task() == 2
    assert len(attempts) == 3
    assert _runs("gave_up") == before


def test_an_error_that_is_not_an_outage_is_not_retried(monkeypatch):
    attempts = _flaky(monkeypatch, KeyError("authorId"))
    before = _runs("gave_up")
    with pytest.raises(KeyError):
        _run_task()
    assert len(attempts) == 1
    assert _runs("gave_up") == before + 1  # the post reached no feed


def test_after_the_last_retry_the_post_counts_as_lost(monkeypatch):
    attempts = _flaky(monkeypatch, *[RedisConnectionError("refused")] * (worker.fan_out.max_retries + 1))
    before = _runs("gave_up")
    with pytest.raises(RedisConnectionError):
        _run_task()
    assert len(attempts) == worker.fan_out.max_retries + 1  # the first try and 5 retries
    assert _runs("gave_up") == before + 1  # one post, however many attempts


def test_inline_mode_gives_up_at_the_first_error(started, ada, monkeypatch):  # noqa: F811
    async def broken(*_):
        raise RedisConnectionError("refused")

    monkeypatch.setattr(fanout, "fan_out_post", broken)
    before_error, before_lost = _runs("error"), _runs("gave_up")
    _post(started, ada[1])
    _drain(started)
    assert (_runs("error"), _runs("gave_up")) == (before_error + 1, before_lost + 1)


@pytest.mark.parametrize("result", ["ok", "no_post", "error", "gave_up"])
def test_every_result_is_exported_from_the_start(result):
    assert REGISTRY.get_sample_value("feed_fanout_runs_total", {"result": result}) is not None


def test_a_killed_workers_task_is_given_back_soon_but_not_while_it_waits_for_a_retry():
    """The Redis broker's default is one hour, during which a post would be missing from the feeds (S4-10)."""
    options = worker.celery_app.conf.broker_transport_options
    assert worker.fan_out.retry_backoff_max < options["visibility_timeout"] <= 120
