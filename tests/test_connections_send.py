"""S2-04: POST /connections, one link per pair of accounts in either direction (FR-07)."""

import asyncio

import pytest
from bson import ObjectId
from pymongo.errors import DuplicateKeyError

from app.connections.store import (
    CONNECTIONS,
    PAIR_KEY_INDEX,
    AlreadyLinked,
    ConnectionStatus,
    pair_key,
    send_request,
)
from tests.test_profiles import STUDENT, TEACHER, _sign_up


@pytest.fixture
def started(services_client):
    """The app's startup tasks (users, connections, posts, likes and comments
    indexes) have finished, so the
    database is never dropped under them."""

    async def wait():
        state = services_client.app.state
        await asyncio.wait(
            {
                state.users_startup_task,
                state.connections_startup_task,
                state.posts_startup_task,
                state.likes_startup_task,
                state.comments_startup_task,
            }
        )

    services_client.portal.call(wait)
    return services_client


@pytest.fixture
def ada(started):
    return _sign_up(started, STUDENT)


@pytest.fixture
def alan(started):
    return _sign_up(started, TEACHER)


def _send(client, headers, user_id):
    return client.post("/connections", json={"userId": user_id}, headers=headers)


def _links(client):
    return client.portal.call(lambda: client.app.state.db[CONNECTIONS].find({}).to_list())


def _connection_state(client, headers, name):
    """The `connection` search shows for that person."""
    items = client.get("/users", params={"q": name}, headers=headers).json()["items"]
    assert len(items) == 1, items
    return items[0]["connection"]


def _requests(client, result):
    for line in client.get("/metrics").text.splitlines():
        if line.startswith(f'connections_requests_total{{result="{result}"}}'):
            return float(line.split()[-1])
    raise AssertionError(f"connections_requests_total{{result={result}}} not exported")


# ---------- sending ----------


def test_send_creates_a_pending_request(started, ada, alan):
    ada_id, ada_headers = ada
    alan_id, alan_headers = alan

    response = _send(started, ada_headers, alan_id)

    assert response.status_code == 201, response.text
    body = response.json()
    assert {k: body[k] for k in ("requesterId", "addresseeId", "status")} == {
        "requesterId": ada_id,
        "addresseeId": alan_id,
        "status": "pending",
    }
    assert ObjectId.is_valid(body["id"]) and body["createdAt"]
    [link] = _links(started)
    assert link["pairKey"] == pair_key(ada_id, alan_id)
    assert link["requesterId"] == ObjectId(ada_id) and link["addresseeId"] == ObjectId(alan_id)
    # Search reads the same document: each side sees it from their own point of view.
    assert _connection_state(started, ada_headers, "alan") == "pending_sent"
    assert _connection_state(started, alan_headers, "ada") == "pending_received"


def test_a_second_request_in_the_same_direction_is_a_409(started, ada, alan):
    _, ada_headers = ada
    alan_id, _ = alan
    assert _send(started, ada_headers, alan_id).status_code == 201

    response = _send(started, ada_headers, alan_id)

    assert response.status_code == 409
    assert response.json() == {"detail": "Connection request already sent"}
    assert len(_links(started)) == 1


def test_a_request_in_the_other_direction_is_a_409(started, ada, alan):
    ada_id, ada_headers = ada
    alan_id, alan_headers = alan
    assert _send(started, ada_headers, alan_id).status_code == 201

    response = _send(started, alan_headers, ada_id)

    assert response.status_code == 409
    assert response.json()["detail"].startswith("This person already asked to connect with you")
    [link] = _links(started)
    assert link["requesterId"] == ObjectId(ada_id)  # the first request is kept as it was


def test_already_connected_is_a_409_in_both_directions(started, ada, alan):
    ada_id, ada_headers = ada
    alan_id, alan_headers = alan
    assert _send(started, ada_headers, alan_id).status_code == 201
    started.portal.call(
        lambda: started.app.state.db[CONNECTIONS].update_many({}, {"$set": {"status": ConnectionStatus.ACCEPTED.value}})
    )

    for headers, other in ((ada_headers, alan_id), (alan_headers, ada_id)):
        response = _send(started, headers, other)
        assert response.status_code == 409
        assert response.json() == {"detail": "Already connected"}
    assert len(_links(started)) == 1


@pytest.mark.parametrize("who_asks_again", ["requester", "addressee"])
def test_after_a_rejection_either_side_can_ask_again(started, ada, alan, who_asks_again):
    ada_id, ada_headers = ada
    alan_id, alan_headers = alan
    first = _send(started, ada_headers, alan_id).json()
    started.portal.call(
        lambda: started.app.state.db[CONNECTIONS].update_many({}, {"$set": {"status": ConnectionStatus.REJECTED.value}})
    )
    headers, me, other = (
        (ada_headers, ada_id, alan_id) if who_asks_again == "requester" else (alan_headers, alan_id, ada_id)
    )

    response = _send(started, headers, other)

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["id"] == first["id"]  # the same link, reopened: still one per pair
    assert (body["requesterId"], body["addresseeId"], body["status"]) == (me, other, "pending")
    assert len(_links(started)) == 1


# ---------- refused requests ----------


def test_connecting_with_yourself_is_a_422(started, ada):
    ada_id, ada_headers = ada
    response = _send(started, ada_headers, ada_id)
    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", "userId"]
    assert _links(started) == []


def test_an_unknown_account_is_a_404(started, ada):
    _, ada_headers = ada
    response = _send(started, ada_headers, str(ObjectId()))
    assert response.status_code == 404
    assert response.json() == {"detail": "User not found"}
    assert _links(started) == []


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"userId": "nope"},
        {"userId": "6B0B8E4C90F036645DC31E47"},
        {"userId": None},
        {"userId": "6b0b8e4c90f036645dc31e47", "status": "accepted"},
    ],
)
def test_a_malformed_body_is_a_422(started, ada, body):
    _, ada_headers = ada
    assert started.post("/connections", json=body, headers=ada_headers).status_code == 422


def test_a_token_is_required(started, alan):
    alan_id, _ = alan
    assert started.post("/connections", json={"userId": alan_id}).status_code == 401


def test_redis_down_is_a_503(started, ada, alan, redis_down):
    _, ada_headers = ada
    alan_id, _ = alan
    assert _send(started, ada_headers, alan_id).status_code == 503
    assert _links(started) == []


# ---------- the unique index ----------


def test_the_unique_pair_key_index_exists_after_startup(started):
    indexes = started.portal.call(lambda: started.app.state.db[CONNECTIONS].index_information())
    assert indexes[PAIR_KEY_INDEX]["unique"] is True
    assert indexes[PAIR_KEY_INDEX]["key"] == [("pairKey", 1)]


def test_the_first_request_creates_the_index_if_startup_could_not(started, ada, alan):
    _, ada_headers = ada
    alan_id, _ = alan
    started.portal.call(lambda: started.app.state.db[CONNECTIONS].drop())
    started.app.state.connection_indexes_ready = False

    assert _send(started, ada_headers, alan_id).status_code == 201
    indexes = started.portal.call(lambda: started.app.state.db[CONNECTIONS].index_information())
    assert indexes[PAIR_KEY_INDEX]["unique"] is True


def test_the_index_refuses_a_second_link_for_the_same_pair(started, ada, alan):
    ada_id, ada_headers = ada
    alan_id, _ = alan
    assert _send(started, ada_headers, alan_id).status_code == 201
    with pytest.raises(DuplicateKeyError):
        started.portal.call(
            lambda: started.app.state.db[CONNECTIONS].insert_one({"pairKey": pair_key(alan_id, ada_id)})
        )


def test_simultaneous_requests_from_both_sides_leave_one_link(started, ada, alan):
    """Both read "no link" before either inserts: the unique index lets one in, the other is a duplicate."""
    ada_id, _ = ada
    alan_id, _ = alan
    app = started.app

    async def race():
        return await asyncio.gather(
            send_request(app, ada_id, alan_id), send_request(app, alan_id, ada_id), return_exceptions=True
        )

    for _ in range(5):
        started.portal.call(lambda: app.state.db[CONNECTIONS].delete_many({}))
        results = started.portal.call(race)
        assert sum(isinstance(r, dict) for r in results) == 1, results
        assert sum(isinstance(r, AlreadyLinked) for r in results) == 1, results
        assert len(_links(started)) == 1


# ---------- metric ----------


def test_requests_are_counted_by_outcome(started, ada, alan):
    _, ada_headers = ada
    alan_id, _ = alan
    sent, duplicate = _requests(started, "sent"), _requests(started, "duplicate")

    _send(started, ada_headers, alan_id)
    _send(started, ada_headers, alan_id)

    assert _requests(started, "sent") == sent + 1
    assert _requests(started, "duplicate") == duplicate + 1
