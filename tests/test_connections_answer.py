"""S2-05: accept or reject a request (only the addressee, only once), and the lists of
connections and pending requests (only the caller's own)."""

import asyncio
from datetime import UTC, datetime

import pytest
from bson import ObjectId

from app.connections.store import CONNECTIONS, AlreadyAnswered, ConnectionStatus, answer_request, pair_key
from app.users.store import USERS
from tests.test_connections_send import _links, _send, started  # noqa: F401
from tests.test_profiles import STUDENT, TEACHER, _sign_up
from tests.test_search import _add

STAFF = {
    "firstName": "Grace",
    "lastName": "Hopper",
    "email": "grace@example.com",
    "password": "cobol-compiler",
    "userType": "staff",
    "adminRole": "Registrar",
}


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
def ada_asked_alan(started, ada, alan):  # noqa: F811
    """Ada sent Alan a request: its id."""
    _, ada_headers = ada
    alan_id, _ = alan
    response = _send(started, ada_headers, alan_id)
    assert response.status_code == 201, response.text
    return response.json()["id"]


def _answer(client, headers, link_id, verb):
    return client.post(f"/connections/{link_id}/{verb}", headers=headers)


def _state(client, headers, name):
    items = client.get("/users", params={"q": name}, headers=headers).json()["items"]
    assert len(items) == 1, items
    return items[0]["connection"]


def _link(client, requester, addressee, status, created=None):
    """Insert a link directly (as the routes would leave it): its id."""
    oid = ObjectId.from_datetime(created) if created else ObjectId()
    doc = {
        "_id": oid,
        "requesterId": ObjectId(requester),
        "addresseeId": ObjectId(addressee),
        "pairKey": pair_key(requester, addressee),
        "status": status,
        "createdAt": datetime.now(UTC),
    }
    client.portal.call(client.app.state.db[CONNECTIONS].insert_one, doc)
    return str(oid)


def _metric(client, name, result):
    for line in client.get("/metrics").text.splitlines():
        if line.startswith(f'{name}_total{{result="{result}"}}'):
            return float(line.split()[-1])
    raise AssertionError(f"{name}_total{{result={result}}} not exported")


# ---------- accept and reject ----------


def test_the_addressee_accepts_and_both_are_connected(started, ada, alan, ada_asked_alan):  # noqa: F811
    ada_id, ada_headers = ada
    alan_id, alan_headers = alan

    response = _answer(started, alan_headers, ada_asked_alan, "accept")

    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["id"], body["requesterId"], body["addresseeId"], body["status"]) == (
        ada_asked_alan,
        ada_id,
        alan_id,
        "accepted",
    )
    assert body["respondedAt"]
    assert _state(started, ada_headers, "alan") == "connected"
    assert _state(started, alan_headers, "ada") == "connected"
    assert _send(started, alan_headers, ada_id).json() == {"detail": "Already connected"}


def test_the_addressee_rejects_and_search_shows_none_again(started, ada, alan, ada_asked_alan):  # noqa: F811
    _, ada_headers = ada
    alan_id, alan_headers = alan

    response = _answer(started, alan_headers, ada_asked_alan, "reject")

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "rejected" and response.json()["respondedAt"]
    assert _state(started, ada_headers, "alan") == "none"
    assert _state(started, alan_headers, "ada") == "none"
    # Asking again reopens the same link, without the old answer.
    again = _send(started, ada_headers, alan_id).json()
    assert (again["id"], again["status"], again["respondedAt"]) == (ada_asked_alan, "pending", None)


@pytest.mark.parametrize("verb", ["accept", "reject"])
def test_the_requester_cannot_answer_their_own_request(started, ada, ada_asked_alan, verb):  # noqa: F811
    _, ada_headers = ada
    response = _answer(started, ada_headers, ada_asked_alan, verb)
    assert response.status_code == 403
    assert response.json() == {"detail": "Only the person you asked can answer this request"}
    assert _links(started)[0]["status"] == "pending"


@pytest.mark.parametrize("verb", ["accept", "reject"])
def test_someone_else_s_link_reads_as_not_found(started, grace, ada_asked_alan, verb):  # noqa: F811
    _, grace_headers = grace
    response = _answer(started, grace_headers, ada_asked_alan, verb)
    assert response.status_code == 404
    assert response.json() == {"detail": "Connection not found"}
    assert _links(started)[0]["status"] == "pending"


def test_an_unknown_or_malformed_id(started, alan):  # noqa: F811
    _, alan_headers = alan
    assert _answer(started, alan_headers, str(ObjectId()), "accept").status_code == 404
    assert _answer(started, alan_headers, "nope", "accept").status_code == 422


@pytest.mark.parametrize(
    ("first", "second", "detail"),
    [
        ("accept", "accept", "Request already accepted"),
        ("accept", "reject", "Request already accepted"),
        ("reject", "accept", "Request already rejected"),
        ("reject", "reject", "Request already rejected"),
    ],
)
def test_a_request_is_answered_once(started, alan, ada_asked_alan, first, second, detail):  # noqa: F811
    _, alan_headers = alan
    assert _answer(started, alan_headers, ada_asked_alan, first).status_code == 200

    response = _answer(started, alan_headers, ada_asked_alan, second)

    assert response.status_code == 409
    assert response.json() == {"detail": detail}


def test_accept_and_reject_at_the_same_moment_only_one_applies(started, ada, alan):  # noqa: F811
    ada_id, _ = ada
    alan_id, _ = alan
    db = started.app.state.db

    async def race(link_id):
        return await asyncio.gather(
            answer_request(db, alan_id, link_id, accept=True),
            answer_request(db, alan_id, link_id, accept=False),
            return_exceptions=True,
        )

    for _ in range(5):
        started.portal.call(lambda: db[CONNECTIONS].delete_many({}))
        link_id = _link(started, ada_id, alan_id, ConnectionStatus.PENDING.value)
        results = started.portal.call(race, link_id)
        applied = [r for r in results if isinstance(r, dict)]
        assert len(applied) == 1, results
        assert sum(isinstance(r, AlreadyAnswered) for r in results) == 1, results
        assert _links(started)[0]["status"] == applied[0]["status"]


def test_a_token_is_required(started, ada_asked_alan):  # noqa: F811
    assert started.post(f"/connections/{ada_asked_alan}/accept").status_code == 401
    assert started.get("/connections").status_code == 401
    assert started.get("/connections/requests").status_code == 401


def test_answers_are_counted(started, alan, ada_asked_alan):  # noqa: F811
    _, alan_headers = alan
    accepted = _metric(started, "connections_responses", "accepted")
    rejected = _metric(started, "connections_responses", "rejected")

    _answer(started, alan_headers, ada_asked_alan, "accept")
    _answer(started, alan_headers, ada_asked_alan, "reject")  # refused (409): not counted

    assert _metric(started, "connections_responses", "accepted") == accepted + 1
    assert _metric(started, "connections_responses", "rejected") == rejected


# ---------- lists ----------


def _names(response):
    assert response.status_code == 200, response.text
    return [f"{item['user']['firstName']} {item['user']['lastName']}" for item in response.json()["items"]]


def test_connections_lists_accepted_links_in_both_directions(started, ada):  # noqa: F811
    ada_id, ada_headers = ada
    asked_by_ada = _add(started, "Sara", "Ben-Ali", "teacher")
    asked_ada = _add(started, "Omar", "Trabelsi", "staff")
    pending = _add(started, "Nour", "Saidi")
    rejected = _add(started, "Ali", "Sassi")
    _link(started, ada_id, asked_by_ada, "accepted")
    _link(started, asked_ada, ada_id, "accepted")
    _link(started, ada_id, pending, "pending")
    _link(started, rejected, ada_id, "rejected")

    response = started.get("/connections", headers=ada_headers)

    assert _names(response) == ["Omar Trabelsi", "Sara Ben-Ali"]  # newest first
    for item in response.json()["items"]:
        assert item["status"] == "accepted"
        assert item["user"]["connection"] == "connected"
        assert "email" not in item["user"] and "bio" not in item["user"]
        assert ada_id in (item["requesterId"], item["addresseeId"]) and item["user"]["id"] != ada_id
    assert response.json()["nextCursor"] is None


def test_requests_received_and_sent(started, ada):  # noqa: F811
    ada_id, ada_headers = ada
    sara = _add(started, "Sara", "Ben-Ali", "teacher")
    omar = _add(started, "Omar", "Trabelsi", "staff")
    nour = _add(started, "Nour", "Saidi")
    ali = _add(started, "Ali", "Sassi")
    _link(started, sara, ada_id, "pending")  # received
    _link(started, ada_id, omar, "pending")  # sent
    _link(started, nour, ada_id, "rejected")  # neither
    _link(started, ada_id, ali, "accepted")  # neither

    received = started.get("/connections/requests", headers=ada_headers)
    sent = started.get("/connections/requests", params={"direction": "sent"}, headers=ada_headers)

    assert _names(received) == ["Sara Ben-Ali"]
    assert received.json()["items"][0]["user"]["connection"] == "pending_received"
    assert _names(sent) == ["Omar Trabelsi"]
    assert sent.json()["items"][0]["user"]["connection"] == "pending_sent"


def test_lists_show_only_the_caller_s_own_links(started, ada, alan, grace):  # noqa: F811
    _, ada_headers = ada
    alan_id, _ = alan
    grace_id, _ = grace
    _link(started, alan_id, grace_id, "pending")
    for path, params in (
        ("/connections", {}),
        ("/connections/requests", {}),
        ("/connections/requests", {"direction": "sent"}),
    ):
        assert started.get(path, params=params, headers=ada_headers).json() == {"items": [], "nextCursor": None}


def test_an_empty_list(started, ada):  # noqa: F811
    _, ada_headers = ada
    assert started.get("/connections", headers=ada_headers).json() == {"items": [], "nextCursor": None}


def test_pages_never_skip_or_repeat(started, ada):  # noqa: F811
    ada_id, ada_headers = ada
    people = {}
    for n in range(25):
        user_id = _add(started, f"Person{n:02d}", "Test")
        people[_link(started, user_id, ada_id, "accepted")] = user_id

    seen, cursor, pages = [], None, 0
    while True:
        params = {"limit": 10, **({"cursor": cursor} if cursor else {})}
        page = started.get("/connections", params=params, headers=ada_headers).json()
        seen += [item["id"] for item in page["items"]]
        pages += 1
        if pages == 1:
            # A link created after the first page is newer: it never shows up in the later pages.
            _link(started, _add(started, "Late", "Comer"), ada_id, "accepted")
        cursor = page["nextCursor"]
        if cursor is None:
            break

    assert pages == 3
    assert seen == sorted(people, reverse=True)  # all 25, newest first, once each


def test_a_deleted_account_is_left_out(started, ada):  # noqa: F811
    ada_id, ada_headers = ada
    gone = _add(started, "Gone", "Away")
    _link(started, gone, ada_id, "accepted")
    _link(started, _add(started, "Still", "Here"), ada_id, "accepted")
    started.portal.call(started.app.state.db[USERS].delete_one, {"_id": ObjectId(gone)})

    assert _names(started.get("/connections", headers=ada_headers)) == ["Still Here"]


@pytest.mark.parametrize(
    ("path", "params"),
    [
        ("/connections", {"limit": 0}),
        ("/connections", {"limit": 51}),
        ("/connections", {"cursor": "nope"}),
        ("/connections/requests", {"direction": "both"}),
        ("/connections/requests", {"cursor": "6B0B8E4C90F036645DC31E47"}),
    ],
)
def test_bad_list_parameters_are_a_422(started, ada, path, params):  # noqa: F811
    _, ada_headers = ada
    assert started.get(path, params=params, headers=ada_headers).status_code == 422


@pytest.mark.parametrize(
    "query",
    [
        {"$or": [{"requesterId": "ME", "status": "accepted"}, {"addresseeId": "ME", "status": "accepted"}]},
        {"addresseeId": "ME", "status": "pending"},
        {"requesterId": "ME", "status": "pending"},
    ],
)
def test_list_queries_use_the_indexes(started, ada, query):  # noqa: F811
    ada_id, _ = ada
    me = ObjectId(ada_id)
    for n in range(30):
        _link(started, _add(started, f"P{n}", "Test"), ada_id, ["accepted", "pending"][n % 2])
    query = _replace(query, me)
    db = started.app.state.db
    explain = started.portal.call(
        db.command, {"explain": {"find": CONNECTIONS, "filter": query, "sort": {"_id": -1}, "limit": 21}}
    )
    stages = _scans(explain["queryPlanner"]["winningPlan"])
    # The list indexes, not the _id index walked in full with a filter on every document.
    used = {index for stage, index in stages if stage == "IXSCAN"}
    assert used and used <= {"addressee_status", "requester_status"}, stages
    assert not {"COLLSCAN", "SORT"} & {stage for stage, _ in stages}, stages


def _scans(plan):
    """(stage, indexName) of every stage of a winning plan."""
    found = [(plan.get("stage"), plan.get("indexName"))]
    for key in ("inputStage", "queryPlan"):
        if key in plan:
            found += _scans(plan[key])
    for child in plan.get("inputStages", []):
        found += _scans(child)
    return found


def _replace(value, me):
    if value == "ME":
        return me
    if isinstance(value, dict):
        return {k: _replace(v, me) for k, v in value.items()}
    if isinstance(value, list):
        return [_replace(v, me) for v in value]
    return value
