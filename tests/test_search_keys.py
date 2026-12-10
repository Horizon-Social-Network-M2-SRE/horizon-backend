"""S2-03, part 1: every account carries ``searchKeys``, so a search can match the start of any
word of the name through an index (#28)."""

import asyncio

import pytest
from bson import ObjectId

from app.users.store import (
    SEARCH_VERSION,
    USERS,
    ensure_user_indexes_at_startup,
    fill_search_keys,
    normalize_name,
    search_fields,
    search_keys,
)

STUDENT = {
    "firstName": "Sara",
    "lastName": "Ben-Ali",
    "email": "sara@example.com",
    "password": "correct horse battery",
    "userType": "student",
    "major": "Computer Science",
}


def _users(client):
    return client.app.state.db[USERS]


@pytest.fixture
def settled(services_client):
    """The app's own startup task (indexes, then the fill) has finished, so a test's writes and
    fills never run at the same time as it, and the database is not dropped under it."""

    async def wait():
        await asyncio.wait({services_client.app.state.users_startup_task})

    services_client.portal.call(wait)


def _call(client, fn, *args, **kwargs):
    return client.portal.call(lambda: fn(*args, **kwargs))


# ---------- the rule ----------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("  Hélène   DUPONT ", "helene dupont"),
        ("SÁRA", "sara"),
        ("Çağlar Öztürk", "caglar ozturk"),
        ("Straße", "strasse"),
        ("Ada\tLovelace\n", "ada lovelace"),
        ("Ben-Ali", "ben ali"),
        ("O'Neil", "o neil"),
        ("O’Neil", "o neil"),  # curly apostrophe
    ],
)
def test_names_are_lowercased_without_accents_or_extra_spaces(text, expected):
    assert normalize_name(text) == expected


@pytest.mark.parametrize(
    ("first", "last", "keys"),
    [
        ("Sara", "Ben Ali", ["sara ben ali", "ben ali", "ali"]),
        ("Sara", "Ben-Ali", ["sara ben ali", "ben ali", "ali"]),
        ("Liam", "O'Neil", ["liam o neil", "o neil", "neil"]),
        ("Hélène", "Dupont", ["helene dupont", "dupont"]),
        ("Ana", "Ana", ["ana ana", "ana"]),
        ("Jean -", "Luc", ["jean luc", "luc"]),  # a lone hyphen is not a word
        ("", "", []),
    ],
)
def test_keys_start_at_every_word(first, last, keys):
    assert search_keys(first, last) == keys


@pytest.mark.parametrize("typed", ["ben al", "Ben-Ali", "BEN ALI", "ali", "sara ben", "Sára"])
def test_the_search_text_matches_however_the_name_is_typed(typed):
    """#28: "ben al" must find Sara Ben-Ali; the route applies normalize_name to q."""
    assert any(key.startswith(normalize_name(typed)) for key in search_keys("Sara", "Ben-Ali"))


def test_search_name_sorts_accented_names_in_alphabetical_order():
    names = [("Zoé", "Abid"), ("Élodie", "Martin"), ("Emna", "Kh")]
    order = sorted(names, key=lambda n: search_fields(*n)["searchName"])
    assert order == [("Élodie", "Martin"), ("Emna", "Kh"), ("Zoé", "Abid")]


# ---------- written by register and by a name edit ----------


def test_register_stores_the_search_keys(services_client):
    services_client.post("/auth/register", json=STUDENT)
    doc = _call(services_client, _users(services_client).find_one, {"email": "sara@example.com"})
    assert doc["searchKeys"] == ["sara ben ali", "ben ali", "ali"]
    assert doc["searchName"] == "sara ben ali"
    assert doc["searchVersion"] == SEARCH_VERSION


def test_a_name_edit_updates_the_search_keys(services_client):
    user_id = services_client.post("/auth/register", json=STUDENT).json()["id"]
    token = services_client.post(
        "/auth/login", data={"username": STUDENT["email"], "password": STUDENT["password"]}
    ).json()["access_token"]
    response = services_client.patch(
        "/users/me", json={"firstName": "Sára", "lastName": "Haddad"}, headers={"Authorization": f"Bearer {token}"}
    )
    assert response.status_code == 200
    doc = _call(services_client, _users(services_client).find_one, {"_id": ObjectId(user_id)})
    assert doc["searchKeys"] == ["sara haddad", "haddad"]
    assert doc["searchName"] == "sara haddad"


# ---------- accounts created before the field existed ----------


def _old_account(client, first, last, **extra):
    """An account as stored before S2-03 (searchName with accents, no searchKeys), unless extra says otherwise."""
    doc = {"firstName": first, "lastName": last, "searchName": f"{first} {last}".lower(), **extra}
    return _call(client, _users(client).insert_one, doc).inserted_id


@pytest.mark.usefixtures("settled")
def test_fill_gives_keys_to_old_accounts_only(services_client):
    old = _old_account(services_client, "Amine", "Trabelsi", email="amine@example.com")
    services_client.post("/auth/register", json=STUDENT)

    assert _call(services_client, fill_search_keys, services_client.app.state.db) == 1  # not Sara
    doc = _call(services_client, _users(services_client).find_one, {"_id": old})
    assert doc["searchKeys"] == ["amine trabelsi", "trabelsi"]
    assert doc["searchName"] == "amine trabelsi" and doc["searchVersion"] == SEARCH_VERSION
    sara = _call(services_client, _users(services_client).find_one, {"email": "sara@example.com"})
    assert sara["searchKeys"] == ["sara ben ali", "ben ali", "ali"]

    assert _call(services_client, fill_search_keys, services_client.app.state.db) == 0  # nothing left


@pytest.mark.usefixtures("settled")
def test_fill_rebuilds_accounts_built_by_an_older_rule(services_client):
    """A rule change only bumps SEARCH_VERSION: accounts built before get rebuilt at startup."""
    old = _old_account(
        services_client,
        "Sara",
        "Ben-Ali",
        email="sara@example.com",
        searchKeys=["sara ben-ali", "ben-ali", "ali"],
        searchVersion=SEARCH_VERSION - 1,
    )
    assert _call(services_client, fill_search_keys, services_client.app.state.db) == 1
    doc = _call(services_client, _users(services_client).find_one, {"_id": old})
    assert doc["searchKeys"] == ["sara ben ali", "ben ali", "ali"]
    assert doc["searchVersion"] == SEARCH_VERSION


@pytest.mark.usefixtures("settled")
def test_an_account_without_a_last_name_does_not_stop_the_fill(services_client, caplog):
    broken = _call(services_client, _users(services_client).insert_one, {"firstName": "Nour", "email": "n@x.test"})
    fine = _old_account(services_client, "Amine", "Trabelsi", email="amine@example.com")
    assert _call(services_client, fill_search_keys, services_client.app.state.db) == 2
    assert _call(services_client, _users(services_client).find_one, {"_id": broken.inserted_id})["searchKeys"] == [
        "nour"
    ]
    assert _call(services_client, _users(services_client).find_one, {"_id": fine})["searchKeys"] == [
        "amine trabelsi",
        "trabelsi",
    ]
    assert "has no firstName or lastName" in caplog.text
    assert _call(services_client, fill_search_keys, services_client.app.state.db) == 0  # not retried each start


@pytest.mark.usefixtures("settled")
def test_fill_handles_more_than_one_batch(services_client):
    docs = [
        {"firstName": "User", "lastName": f"Number{n}", "searchName": f"user number{n}", "email": f"u{n}@example.com"}
        for n in range(1200)
    ]
    _call(services_client, _users(services_client).insert_many, docs)
    assert _call(services_client, fill_search_keys, services_client.app.state.db) == 1200
    missing = _call(
        services_client, _users(services_client).count_documents, {"searchVersion": {"$ne": SEARCH_VERSION}}
    )
    assert missing == 0


@pytest.mark.usefixtures("settled")
def test_startup_fills_old_accounts(services_client):
    old = _old_account(services_client, "Lina", "Gharbi", email="lina@example.com")
    _call(services_client, ensure_user_indexes_at_startup, services_client.app)
    doc = _call(services_client, _users(services_client).find_one, {"_id": old})
    assert doc["searchKeys"] == ["lina gharbi", "gharbi"]


# ---------- the index ----------


def _winning_stages(plan):
    """Every stage name of the winning plan, nested ones included."""
    stages, todo = [], [plan["queryPlanner"]["winningPlan"]]
    while todo:
        stage = todo.pop()
        stages.append(stage.get("stage"))
        todo += [stage[k] for k in ("inputStage", "queryPlan") if k in stage]
        todo += stage.get("inputStages", [])
    return stages


@pytest.mark.usefixtures("settled")
def test_a_word_prefix_query_uses_the_search_index(services_client):
    services_client.post("/auth/register", json=STUDENT)
    users = _users(services_client)

    found = _call(services_client, users.find({"searchKeys": {"$regex": "^ali"}}).to_list)
    assert [doc["email"] for doc in found] == ["sara@example.com"]  # one result, not one per key

    plan = _call(services_client, users.find({"searchKeys": {"$regex": "^ben"}}).explain)
    stages = _winning_stages(plan)
    assert "IXSCAN" in stages and "COLLSCAN" not in stages, stages


@pytest.mark.usefixtures("settled")
def test_the_search_index_is_created_at_startup(services_client):
    assert services_client.app.state.user_indexes_ready is True
    indexes = _call(services_client, _users(services_client).index_information)
    assert indexes["search_keys"]["key"] == [("searchKeys", 1)]
