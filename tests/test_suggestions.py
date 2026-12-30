"""#83: GET /users/suggestions, people to connect with before any search."""

import pytest
from bson import ObjectId

from app.connections.store import CONNECTIONS, ConnectionStatus
from app.users import suggestions
from app.users.store import FIELD_COLLATION, USERS
from app.users.suggestions import shared_connections_pipeline
from tests.test_profiles import STUDENT, _sign_up
from tests.test_search import _add, _link, _names, _stages
from tests.test_search_keys import settled  # noqa: F401

ACCEPTED, PENDING, REJECTED = ConnectionStatus.ACCEPTED, ConnectionStatus.PENDING, ConnectionStatus.REJECTED
MAJOR = STUDENT["major"]


@pytest.fixture
def caller(services_client, settled):  # noqa: F811
    """Ada Lovelace, a student, signed in: (her id, auth headers)."""
    return _sign_up(services_client, STUDENT)


def _suggest(client, headers, **params):
    return client.get("/users/suggestions", params=params, headers=headers)


def _friend(client, me, name="Friend"):
    friend = _add(client, name, "Connected")
    _link(client, me, friend, ACCEPTED)
    return friend


# ---------- the order ----------


def test_shared_connections_then_same_field_then_newest(services_client, caller):
    me, headers = caller
    one, two = _friend(services_client, me, "One"), _friend(services_client, me, "Two")
    both = _add(services_client, "Both", "Shared")
    single = _add(services_client, "Single", "Shared")
    _link(services_client, one, both, ACCEPTED)
    _link(services_client, both, two, ACCEPTED)  # either direction counts
    _link(services_client, single, one, ACCEPTED)
    _add(services_client, "Same", "Older", major=MAJOR)
    _add(services_client, "Same", "Newer", major=MAJOR)
    _add(services_client, "Any", "Older")
    _add(services_client, "Any", "Newest", "teacher")

    assert _names(_suggest(services_client, headers, limit=20)) == [
        "Both Shared",
        "Single Shared",
        "Same Newer",
        "Same Older",
        "Any Newest",
        "Any Older",
    ]


def test_no_one_is_listed_twice(services_client, caller):
    """Sam is in the three sources at once."""
    me, headers = caller
    sam = _add(services_client, "Sam", "Everywhere", major=MAJOR)
    _link(services_client, _friend(services_client, me), sam, ACCEPTED)
    assert _names(_suggest(services_client, headers)) == ["Sam Everywhere"]


def test_equal_shared_connections_show_the_newest_account_first(services_client, caller):
    me, headers = caller
    friend = _friend(services_client, me)
    for name in ("First", "Second", "Third"):
        _link(services_client, friend, _add(services_client, name, "Shared"), ACCEPTED)
    assert _names(_suggest(services_client, headers, limit=2)) == ["Third Shared", "Second Shared"]


def test_only_accepted_links_count_as_shared(services_client, caller):
    me, headers = caller
    friend = _friend(services_client, me)
    asked = _add(services_client, "Asked", "Only")
    refused = _add(services_client, "Refused", "Only")
    _link(services_client, friend, asked, PENDING)
    _link(services_client, refused, friend, REJECTED)
    _add(services_client, "Newer", "Stranger")
    assert _names(_suggest(services_client, headers))[0] == "Newer Stranger"


def test_a_pending_link_of_the_caller_shares_nothing(services_client, caller):
    me, headers = caller
    asked = _add(services_client, "Asked", "ByMe")
    _link(services_client, me, asked, PENDING)
    _link(services_client, asked, _add(services_client, "Their", "Friend"), ACCEPTED)
    _add(services_client, "Newer", "Stranger")
    assert _names(_suggest(services_client, headers)) == ["Newer Stranger", "Their Friend"]


@pytest.mark.parametrize(
    ("user_type", "field"), [("student", "major"), ("staff", "adminRole"), ("teacher", "speciality")]
)
def test_same_field_for_each_type(services_client, settled, user_type, field):  # noqa: F811
    payload = {k: v for k, v in STUDENT.items() if k != "major"} | {"userType": user_type, field: "Réseaux"}
    _, headers = _sign_up(services_client, payload)
    _add(services_client, "Same", "Field", user_type, **{field: "RESEAUX"})  # typed freely: same field
    _add(services_client, "Longer", "Field", user_type, **{field: "Réseaux et sécurité"})
    other_type = "teacher" if user_type != "teacher" else "student"
    _add(services_client, "Other", "Type", other_type, **{field: "Réseaux"})
    assert _names(_suggest(services_client, headers)) == ["Same Field", "Other Type", "Longer Field"]


# ---------- who is left out ----------


def test_a_new_account_without_connections_gets_suggestions(services_client, caller):
    _, headers = caller
    for n in range(6):
        _add(services_client, "Member", f"N{n}")
    names = _names(_suggest(services_client, headers))
    assert names == ["Member N5", "Member N4", "Member N3", "Member N2", "Member N1"]  # 5 by default


def test_alone_is_an_empty_200(services_client, caller):
    _, headers = caller
    response = _suggest(services_client, headers)
    assert response.status_code == 200
    assert response.json() == {"items": []}


@pytest.mark.parametrize("status", list(ConnectionStatus))
@pytest.mark.parametrize("asked_by_me", [True, False])
def test_anyone_with_a_link_is_left_out(services_client, caller, status, asked_by_me):
    """In every source: the linked person shares a connection, the major, and is the newest account."""
    me, headers = caller
    friend = _friend(services_client, me)
    linked = _add(services_client, "Already", "Linked", major=MAJOR)
    _link(services_client, friend, linked, ACCEPTED)
    _link(services_client, *((me, linked) if asked_by_me else (linked, me)), status)
    assert _names(_suggest(services_client, headers)) == []


def test_deleted_and_incomplete_accounts_do_not_take_a_slot(services_client, caller):
    me, headers = caller
    friend = _friend(services_client, me)
    kept = _add(services_client, "Kept", "Shared")
    incomplete = _add(services_client, "Incomplete", "Shared", major=None)
    for other in (kept, incomplete, str(ObjectId())):  # the last one has no account any more
        _link(services_client, friend, other, ACCEPTED)
    _add(services_client, "Kept", "Same", major=MAJOR)
    _add(services_client, "", "Kept", major=MAJOR, firstName=None)
    _add(services_client, "Kept", "Older")
    _add(services_client, "Kept", "Newest")
    _add(services_client, "Incomplete", "Newest", "teacher", speciality=None)
    assert _names(_suggest(services_client, headers, limit=4)) == [
        "Kept Shared",
        "Kept Same",
        "Kept Newest",
        "Kept Older",
    ]


def test_same_shape_as_a_search_result(services_client, caller):
    _, headers = caller
    user_id = _add(services_client, "Sara", "Ben Ali", "teacher", avatarUrl="https://example.com/sara.png")
    body = _suggest(services_client, headers).json()
    assert body["items"] == services_client.get("/users", params={"q": "sara"}, headers=headers).json()["items"]
    assert body["items"][0]["id"] == user_id
    assert body["items"][0]["connection"] == "none"


def test_a_request_sent_removes_the_person(services_client, caller):
    _, headers = caller
    sara = _add(services_client, "Sara", "Ben Ali")
    assert _names(_suggest(services_client, headers)) == ["Sara Ben Ali"]
    assert services_client.post("/connections", json={"userId": sara}, headers=headers).status_code == 201
    assert _names(_suggest(services_client, headers)) == []


def test_shared_connections_are_counted_over_the_latest_links_only(services_client, caller, monkeypatch):
    me, headers = caller
    monkeypatch.setattr(suggestions, "MAX_CONNECTIONS_READ", 1)
    old, latest = _friend(services_client, me, "Old"), _friend(services_client, me, "Latest")
    _link(services_client, old, _add(services_client, "Through", "Old"), ACCEPTED)
    _link(services_client, latest, _add(services_client, "Through", "Latest"), ACCEPTED)
    _add(services_client, "Newest", "Stranger")
    names = _names(_suggest(services_client, headers))
    assert names == ["Through Latest", "Newest Stranger", "Through Old"]


# ---------- errors ----------


@pytest.mark.parametrize("limit", [0, 21, -1, "many"])
def test_invalid_limit_is_a_422(services_client, caller, limit):
    _, headers = caller
    response = _suggest(services_client, headers, limit=limit)
    assert response.status_code == 422, response.text
    assert response.json()["detail"][0]["loc"] == ["query", "limit"]


@pytest.mark.parametrize("limit", [1, 20])
def test_the_limits_are_accepted(services_client, caller, limit):
    _, headers = caller
    for n in range(21):
        _add(services_client, "Member", f"N{n}")
    assert len(_names(_suggest(services_client, headers, limit=limit))) == limit


def test_signed_in_only(services_client):
    assert services_client.get("/users/suggestions").status_code == 401


# ---------- indexes ----------


def _explain(client, command):
    explained = client.portal.call(client.app.state.db.command, {"explain": command, "verbosity": "queryPlanner"})
    planner = explained["stages"][0]["$cursor"] if "stages" in explained else explained
    return _stages(planner["queryPlanner"]["winningPlan"])


@pytest.mark.parametrize("field", ["major", "adminRole", "speciality"])
@pytest.mark.usefixtures("caller")
def test_the_same_field_query_uses_its_index(services_client, field):
    query = {field: "SRE", "userType": "student", "_id": {"$nin": [ObjectId()]}}
    command = {"find": USERS, "filter": query, "sort": {"_id": -1}, "collation": FIELD_COLLATION.document}
    stages = _explain(services_client, command)
    assert "IXSCAN" in stages and "COLLSCAN" not in stages and "SORT" not in stages, stages


def test_shared_connections_use_the_connection_indexes(services_client, caller):
    me, _ = caller
    friend = _friend(services_client, me)
    pipeline = shared_connections_pipeline([ObjectId(friend)], [ObjectId(me)])
    stages = _explain(services_client, {"aggregate": CONNECTIONS, "pipeline": pipeline, "cursor": {}})
    assert "IXSCAN" in stages and "COLLSCAN" not in stages, stages
