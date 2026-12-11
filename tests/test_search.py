"""S2-03 (#28): GET /users, search by name and type with keyset pages and the caller's connection."""

import base64
from datetime import UTC, datetime

import pytest
from bson import ObjectId

from app.connections.store import CONNECTIONS, ConnectionStatus, pair_key
from app.models.profile import UserType
from app.users.search import CURSOR_MAX_LENGTH, encode_cursor, search_filter
from app.users.store import USERS, search_fields
from tests.test_profiles import STUDENT, _sign_up
from tests.test_search_keys import settled  # noqa: F401

TYPE_FIELD = {"student": "major", "staff": "adminRole", "teacher": "speciality"}


@pytest.fixture
def caller(services_client, settled):  # noqa: F811
    """Ada Lovelace, signed in: (her id, auth headers). The startup task (indexes) has finished."""
    return _sign_up(services_client, STUDENT)


def _add(client, first, last, user_type="student", **extra):
    """Insert an account directly (no bcrypt), with the search fields register writes."""
    doc = {
        "_id": ObjectId(),
        "email": f"{ObjectId()}@example.com",
        "firstName": first,
        "lastName": last,
        "userType": user_type,
        TYPE_FIELD[user_type]: "Something",
        "bio": "not shown in results",
        "createdAt": datetime.now(UTC),
        **search_fields(first, last),
        **extra,
    }
    client.portal.call(client.app.state.db[USERS].insert_one, doc)
    return str(doc["_id"])


def _search(client, headers, **params):
    return client.get("/users", params=params, headers=headers)


def _names(response):
    assert response.status_code == 200, response.text
    return [f"{item['firstName']} {item['lastName']}" for item in response.json()["items"]]


def _searches(client, result):
    for line in client.get("/metrics").text.splitlines():
        if line.startswith(f'users_search_total{{result="{result}"}}'):
            return float(line.split()[-1])
    raise AssertionError(f"users_search_total{{result={result}}} not exported")


# ---------- matching ----------


def test_any_word_start_matches(services_client, caller):
    _, headers = caller
    _add(services_client, "Sara", "Ben-Ali", "teacher")
    _add(services_client, "Benoit", "Martin")
    _add(services_client, "Ali", "Sassi")
    _add(services_client, "Nour", "Saidi")  # "en" and "al" are inside her name, never at a word start

    assert _names(_search(services_client, headers, q="sa")) == ["Ali Sassi", "Nour Saidi", "Sara Ben-Ali"]
    assert _names(_search(services_client, headers, q="ben")) == ["Benoit Martin", "Sara Ben-Ali"]
    assert _names(_search(services_client, headers, q="ben al")) == ["Sara Ben-Ali"]
    assert _names(_search(services_client, headers, q="ali")) == ["Ali Sassi", "Sara Ben-Ali"]
    assert _names(_search(services_client, headers, q="en")) == []


@pytest.mark.parametrize("q", ["SARA", "Sára", "  sara   ben ", "Ben-Ali", "ben'ali", "BEN ALI"])
def test_case_accents_spaces_hyphens_do_not_matter(services_client, caller, q):
    _, headers = caller
    _add(services_client, "Sara", "Ben-Ali")
    assert _names(_search(services_client, headers, q=q)) == ["Sara Ben-Ali"]


@pytest.mark.parametrize("q", [".*", "a.*", "(a+)+$", "[a-z]", "\\", "^", "$"])
def test_regex_characters_are_searched_literally(services_client, caller, q):
    _, headers = caller
    _add(services_client, "Sara", "Ben Ali")
    _add(services_client, "J.R.", "Smith")
    assert _names(_search(services_client, headers, q=q)) == []


def test_a_dot_in_a_name_is_found_as_typed(services_client, caller):
    _, headers = caller
    _add(services_client, "J.R.", "Smith")
    _add(services_client, "Jar", "Jones")
    assert _names(_search(services_client, headers, q="j.r")) == ["J.R. Smith"]


def test_type_filter(services_client, caller):
    _, headers = caller
    _add(services_client, "Sami", "Student")
    _add(services_client, "Sami", "Staff", "staff")
    _add(services_client, "Sami", "Teacher", "teacher")
    assert _names(_search(services_client, headers, q="sami", type="staff")) == ["Sami Staff"]
    assert _names(_search(services_client, headers, q="sami", type="teacher")) == ["Sami Teacher"]
    assert len(_names(_search(services_client, headers, q="sami"))) == 3


def test_sorted_by_name_with_accents(services_client, caller):
    _, headers = caller
    for first in ("Zoé", "Élodie", "Emna", "eya"):
        _add(services_client, first, "Kh")
    assert _names(_search(services_client, headers, q="kh")) == ["Élodie Kh", "Emna Kh", "eya Kh", "Zoé Kh"]


# ---------- what a result holds ----------


def test_result_shape_has_no_email_and_no_bio(services_client, caller):
    _, headers = caller
    user_id = _add(services_client, "Sara", "Ben Ali", "teacher", avatarUrl="https://example.com/sara.png")
    body = _search(services_client, headers, q="sara").json()
    assert body == {
        "items": [
            {
                "id": user_id,
                "firstName": "Sara",
                "lastName": "Ben Ali",
                "userType": "teacher",
                "speciality": "Something",
                "avatarUrl": "https://example.com/sara.png",
                "connection": "none",
            }
        ],
        "nextCursor": None,
    }


def test_the_caller_is_never_a_result(services_client, caller):
    _, headers = caller
    _add(services_client, "Ada", "Byron")
    assert _names(_search(services_client, headers, q="ada")) == ["Ada Byron"]  # not Ada Lovelace herself
    assert _names(_search(services_client, headers, q="lovelace")) == []


def test_empty_result_is_a_200(services_client, caller):
    _, headers = caller
    response = _search(services_client, headers, q="nobody")
    assert response.status_code == 200
    assert response.json() == {"items": [], "nextCursor": None}


def test_an_incomplete_account_is_skipped_not_a_500(services_client, caller):
    _, headers = caller
    _add(services_client, "Sara", "Complete")
    broken = _add(services_client, "Sara", "Broken")
    services_client.portal.call(
        services_client.app.state.db[USERS].update_one, {"_id": ObjectId(broken)}, {"$unset": {"major": ""}}
    )
    assert _names(_search(services_client, headers, q="sara")) == ["Sara Complete"]


# ---------- connection ----------


def _link(client, requester, addressee, status):
    client.portal.call(
        client.app.state.db[CONNECTIONS].insert_one,
        {
            "requesterId": ObjectId(requester),
            "addresseeId": ObjectId(addressee),
            "pairKey": pair_key(requester, addressee),
            "status": status,
            "createdAt": datetime.now(UTC),
        },
    )


def test_connection_from_the_callers_point_of_view(services_client, caller):
    me, headers = caller
    asked_by_me = _add(services_client, "Sam", "Asked")
    asked_me = _add(services_client, "Sam", "Asking")
    friend = _add(services_client, "Sam", "Friend")
    refused = _add(services_client, "Sam", "Refused")
    _add(services_client, "Sam", "Stranger")
    _link(services_client, me, asked_by_me, ConnectionStatus.PENDING)
    _link(services_client, asked_me, me, ConnectionStatus.PENDING)
    _link(services_client, friend, me, ConnectionStatus.ACCEPTED)
    _link(services_client, me, refused, ConnectionStatus.REJECTED)

    items = _search(services_client, headers, q="sam").json()["items"]
    assert {item["lastName"]: item["connection"] for item in items} == {
        "Asked": "pending_sent",
        "Asking": "pending_received",
        "Friend": "connected",
        "Refused": "none",
        "Stranger": "none",
    }


def test_connections_of_other_people_do_not_leak(services_client, caller):
    _, headers = caller
    sam = _add(services_client, "Sam", "One")
    other = _add(services_client, "Lea", "Two")
    _link(services_client, sam, other, ConnectionStatus.ACCEPTED)  # between two other accounts
    assert [item["connection"] for item in _search(services_client, headers, q="sam").json()["items"]] == ["none"]


# ---------- pages ----------


def _walk(client, headers, **params):
    names, cursor, pages = [], None, 0
    while True:
        body = _search(client, headers, **params, **({"cursor": cursor} if cursor else {})).json()
        names += [f"{item['firstName']} {item['lastName']}" for item in body["items"]]
        pages += 1
        cursor = body["nextCursor"]
        if cursor is None:
            return names, pages


def test_large_result_walked_page_by_page(services_client, caller):
    _, headers = caller
    expected = sorted(f"Member {n:03d}" for n in range(120))
    for name in expected:
        _add(services_client, *name.split())
    names, pages = _walk(services_client, headers, q="member", limit=50)
    assert names == expected  # each one exactly once, in order
    assert pages == 3
    names, pages = _walk(services_client, headers, q="member")  # default limit 20
    assert names == expected and pages == 6


def test_same_names_are_split_by_id_without_skipping(services_client, caller):
    _, headers = caller
    ids = sorted(_add(services_client, "Sam", "Same") for _ in range(7))
    seen = []
    cursor = None
    while True:
        body = _search(services_client, headers, q="sam", limit=3, **({"cursor": cursor} if cursor else {})).json()
        seen += [item["id"] for item in body["items"]]
        if not (cursor := body["nextCursor"]):
            break
    assert seen == ids


def test_accounts_added_between_pages_never_cause_a_repeat_or_a_skip(services_client, caller):
    _, headers = caller
    for name in ("Kim B", "Kim D", "Kim F", "Kim H"):
        _add(services_client, *name.split())
    first = _search(services_client, headers, q="kim", limit=2).json()
    assert _names_of(first) == ["Kim B", "Kim D"]
    _add(services_client, "Kim", "A")  # before the cursor: belongs to page 1, not shown again
    _add(services_client, "Kim", "E")  # after it: shown on the next page
    second = _search(services_client, headers, q="kim", limit=10, cursor=first["nextCursor"]).json()
    assert _names_of(second) == ["Kim E", "Kim F", "Kim H"]
    assert second["nextCursor"] is None


def _names_of(body):
    return [f"{item['firstName']} {item['lastName']}" for item in body["items"]]


@pytest.mark.parametrize(
    ("first", "last"),
    [("A" * 100, "B" * 100), ("李" * 100, "王" * 100), ("س" * 100, "ع" * 100), ("𝒜" * 100, "😀" * 100)],
    ids=["latin", "chinese", "arabic", "4-byte"],
)
def test_longest_names_still_get_a_next_page(services_client, caller, first, last):
    """Names may be 100 + 100 characters: the cursor holding them must still be accepted (#39 review)."""
    _, headers = caller
    for n in range(3):
        _add(services_client, first, f"{last}{n}"[-100:] if n else last)
    q = first[:10]
    page1 = _search(services_client, headers, q=q, limit=2).json()
    assert len(page1["items"]) == 2 and page1["nextCursor"] is not None
    assert len(page1["nextCursor"]) <= CURSOR_MAX_LENGTH
    page2 = _search(services_client, headers, q=q, limit=2, cursor=page1["nextCursor"])
    assert page2.status_code == 200, page2.text
    assert len(page2.json()["items"]) == 1 and page2.json()["nextCursor"] is None


def test_last_full_page_has_no_next_cursor(services_client, caller):
    _, headers = caller
    for n in range(4):
        _add(services_client, "Lou", f"N{n}")
    assert _search(services_client, headers, q="lou", limit=4).json()["nextCursor"] is None
    assert _search(services_client, headers, q="lou", limit=3).json()["nextCursor"] is not None


# ---------- errors ----------


def _bad_cursor(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


@pytest.mark.parametrize(
    "params",
    [
        {},
        {"q": ""},
        {"q": "   "},
        {"q": "-"},
        {"q": "' -"},
        {"q": "a" * 51},
        {"q": "sara", "type": "admin"},
        {"q": "sara", "limit": 0},
        {"q": "sara", "limit": 51},
        {"q": "sara", "limit": "many"},
        {"q": "sara", "cursor": "not a cursor!"},
        {"q": "sara", "cursor": "é"},
        {"q": "sara", "cursor": "abc€"},
        {"q": "sara", "cursor": _bad_cursor(b"\xff\xfe")},
        {"q": "sara", "cursor": _bad_cursor(b'"just a string"')},
        {"q": "sara", "cursor": _bad_cursor(b"[]")},
        {"q": "sara", "cursor": _bad_cursor(b'{"n": "sara"}')},
        {"q": "sara", "cursor": _bad_cursor(b'{"n": "sara", "i": "nope"}')},
        {"q": "sara", "cursor": _bad_cursor(b'{"n": 1, "i": "6b0b8e4c90f036645dc31e47"}')},
        {"q": "sara", "cursor": "x" * (CURSOR_MAX_LENGTH + 1)},
    ],
)
def test_invalid_parameters_are_a_422(services_client, caller, params):
    _, headers = caller
    response = _search(services_client, headers, **params)
    assert response.status_code == 422, response.text
    assert isinstance(response.json()["detail"], list)  # FastAPI's validation format


def test_a_cursor_made_by_the_api_is_accepted(services_client, caller):
    _, headers = caller
    cursor = encode_cursor("sara", ObjectId())
    assert _search(services_client, headers, q="sara", cursor=cursor).status_code == 200


def test_signed_in_only(services_client):
    assert services_client.get("/users", params={"q": "sara"}).status_code == 401


def test_redis_down_is_a_503(services_client, caller, redis_down):
    _, headers = caller
    response = _search(services_client, headers, q="sara")
    assert response.status_code == 503
    assert response.headers["retry-after"] == "5"


# ---------- index and metric ----------


def _stages(plan):
    stages = [plan.get("stage")]
    for key in ("inputStage", "queryPlan"):
        if key in plan:
            stages += _stages(plan[key])
    for child in plan.get("inputStages", []):
        stages += _stages(child)
    return stages


@pytest.mark.parametrize("after", [None, ("sara ben ali", ObjectId())], ids=["first page", "next page"])
@pytest.mark.usefixtures("caller")
def test_the_query_uses_the_search_keys_index(services_client, after):
    for n in range(30):
        _add(services_client, f"Person{n}", "Somebody")

    db = services_client.app.state.db
    query = search_filter("ben al", ObjectId(), UserType.TEACHER, after)
    explain = services_client.portal.call(
        db.command, {"explain": {"find": USERS, "filter": query, "sort": {"searchName": 1, "_id": 1}, "limit": 21}}
    )
    stages = _stages(explain["queryPlanner"]["winningPlan"])
    assert "IXSCAN" in stages and "COLLSCAN" not in stages, stages


def test_searches_are_counted_once_per_search(services_client, caller):
    _, headers = caller
    for n in range(3):
        _add(services_client, "Max", f"N{n}")
    results, empty = _searches(services_client, "results"), _searches(services_client, "empty")
    first = _search(services_client, headers, q="max", limit=2).json()
    _search(services_client, headers, q="max", limit=2, cursor=first["nextCursor"])  # "show more": same search
    _search(services_client, headers, q="nobody")
    assert _searches(services_client, "results") == results + 1
    assert _searches(services_client, "empty") == empty + 1
