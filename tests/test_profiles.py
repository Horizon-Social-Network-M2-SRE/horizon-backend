"""S2-02: view and edit profiles, with a Redis profile cache invalidated on edit."""

import pytest
from bson import ObjectId

from app.users.profiles import PROFILE_CACHE_TTL_SECONDS, cache_key
from app.users.store import USERS

STUDENT = {
    "firstName": "Ada",
    "lastName": "Lovelace",
    "email": "ada@example.com",
    "password": "correct horse battery",
    "userType": "student",
    "major": "Computer Science",
}
TEACHER = {
    "firstName": "Alan",
    "lastName": "Turing",
    "email": "alan@example.com",
    "password": "enigma-machine",
    "userType": "teacher",
    "speciality": "Cryptography",
}


def _sign_up(client, body):
    """Register, then log in: (user id, auth headers)."""
    user_id = client.post("/auth/register", json=body).json()["id"]
    token = client.post("/auth/login", data={"username": body["email"], "password": body["password"]}).json()[
        "access_token"
    ]
    return user_id, {"Authorization": f"Bearer {token}"}


@pytest.fixture
def ada(services_client):
    return _sign_up(services_client, STUDENT)


@pytest.fixture
def alan(services_client):
    return _sign_up(services_client, TEACHER)


def _db(client):
    return client.app.state.db[USERS]


def _call(client, fn, *args):
    return client.portal.call(fn, *args)


def _count(client, result):
    for line in client.get("/metrics").text.splitlines():
        if line.startswith(f'users_profile_cache_total{{result="{result}"}}'):
            return float(line.split()[-1])
    raise AssertionError(f"users_profile_cache_total{{result={result}}} not exported")


# ---------- view ----------


def test_me_returns_the_account_with_the_email(services_client, ada):
    user_id, headers = ada
    response = services_client.get("/users/me", headers=headers)
    assert response.status_code == 200
    assert response.json() == {
        "id": user_id,
        "firstName": "Ada",
        "lastName": "Lovelace",
        "bio": None,
        "avatarUrl": None,
        "userType": "student",
        "major": "Computer Science",
        "email": "ada@example.com",
    }


def test_another_user_is_public_without_the_email(services_client, ada, alan):
    alan_id, _ = alan
    _, headers = ada
    response = services_client.get(f"/users/{alan_id}", headers=headers)
    assert response.status_code == 200
    body = response.json()
    assert body["userType"] == "teacher"
    assert body["speciality"] == "Cryptography"
    assert "email" not in body
    assert "passwordHash" not in body


def test_public_view_has_no_email_even_from_the_cache(services_client, ada, alan):
    alan_id, alan_headers = alan
    _, headers = ada
    services_client.get("/users/me", headers=alan_headers)  # puts Alan, with his email, in the cache
    assert "email" not in services_client.get(f"/users/{alan_id}", headers=headers).json()


def test_unknown_user_is_404(services_client, ada):
    _, headers = ada
    response = services_client.get(f"/users/{ObjectId()}", headers=headers)
    assert response.status_code == 404
    assert response.json() == {"detail": "User not found"}


def test_me_is_404_once_the_account_is_gone(services_client, ada):
    user_id, headers = ada
    _call(services_client, _db(services_client).delete_one, {"_id": ObjectId(user_id)})
    assert services_client.get("/users/me", headers=headers).status_code == 404
    assert services_client.patch("/users/me", json={"bio": "x"}, headers=headers).status_code == 404


@pytest.mark.parametrize(("method", "path"), [("GET", "/users/me"), ("PATCH", "/users/me")])
def test_profile_routes_need_a_token(client, method, path):
    assert client.request(method, path, json={}).status_code == 401


# ---------- cache ----------


def test_second_read_is_a_cache_hit(services_client, ada):
    user_id, headers = ada
    hits, misses = _count(services_client, "hit"), _count(services_client, "miss")

    services_client.get("/users/me", headers=headers)
    # Changed behind the API's back: a cache hit still answers the cached profile.
    _call(services_client, _db(services_client).update_one, {"_id": ObjectId(user_id)}, {"$set": {"major": "Maths"}})
    assert services_client.get("/users/me", headers=headers).json()["major"] == "Computer Science"

    assert _count(services_client, "miss") - misses == 1
    assert _count(services_client, "hit") - hits == 1
    ttl = _call(services_client, services_client.app.state.redis.ttl, cache_key(user_id))
    assert 0 < ttl <= PROFILE_CACHE_TTL_SECONDS


def test_unknown_user_is_not_cached(services_client, ada):
    _, headers = ada
    missing = str(ObjectId())
    services_client.get(f"/users/{missing}", headers=headers)
    assert _call(services_client, services_client.app.state.redis.exists, cache_key(missing)) == 0


def test_edit_invalidates_the_cache(services_client, ada, alan):
    user_id, headers = ada
    _, alan_headers = alan
    services_client.get("/users/me", headers=headers)
    services_client.get(f"/users/{user_id}", headers=alan_headers)

    services_client.patch("/users/me", json={"major": "Software Engineering"}, headers=headers)

    assert _call(services_client, services_client.app.state.redis.exists, cache_key(user_id)) == 0
    assert services_client.get("/users/me", headers=headers).json()["major"] == "Software Engineering"
    assert services_client.get(f"/users/{user_id}", headers=alan_headers).json()["major"] == "Software Engineering"


# ---------- edit ----------


def test_edit_changes_only_the_fields_sent(services_client, ada):
    user_id, headers = ada
    response = services_client.patch(
        "/users/me",
        json={"bio": "  Into SRE  ", "avatarUrl": "https://example.com/ada.png", "major": "Data Science"},
        headers=headers,
    )
    assert response.status_code == 200
    body = response.json()
    assert body["bio"] == "Into SRE"
    assert body["avatarUrl"] == "https://example.com/ada.png"
    assert body["major"] == "Data Science"
    assert (body["firstName"], body["lastName"], body["email"]) == ("Ada", "Lovelace", "ada@example.com")
    doc = _call(services_client, _db(services_client).find_one, {"_id": ObjectId(user_id)})
    assert doc["major"] == "Data Science"
    assert doc["passwordHash"].startswith("$argon2")  # untouched


def test_editing_the_name_updates_search_name(services_client, ada):
    user_id, headers = ada
    services_client.patch("/users/me", json={"lastName": "King"}, headers=headers)
    doc = _call(services_client, _db(services_client).find_one, {"_id": ObjectId(user_id)})
    assert (doc["firstName"], doc["lastName"], doc["searchName"]) == ("Ada", "King", "ada king")


def test_bio_and_avatar_sent_as_null_are_removed(services_client, ada):
    user_id, headers = ada
    services_client.patch("/users/me", json={"bio": "Hello", "avatarUrl": "https://x.test/a.png"}, headers=headers)
    response = services_client.patch("/users/me", json={"bio": None, "avatarUrl": None}, headers=headers)
    assert response.status_code == 200
    assert (response.json()["bio"], response.json()["avatarUrl"]) == (None, None)
    doc = _call(services_client, _db(services_client).find_one, {"_id": ObjectId(user_id)})
    assert "bio" not in doc
    assert "avatarUrl" not in doc


def test_empty_edit_returns_the_profile_unchanged(services_client, ada):
    _, headers = ada
    response = services_client.patch("/users/me", json={}, headers=headers)
    assert response.status_code == 200
    assert response.json()["major"] == "Computer Science"


@pytest.mark.parametrize(
    "body",
    [
        {"email": "new@example.com"},  # email cannot be changed
        {"userType": "teacher"},  # nor the user type
        {"passwordHash": "x"},  # unknown field
        {"firstName": None},  # required fields cannot be cleared
        {"major": None},
        {"firstName": "   "},  # blank once stripped
        {"bio": "x" * 501},
    ],
)
def test_invalid_edits_are_422_and_change_nothing(services_client, ada, body):
    user_id, headers = ada
    before = _call(services_client, _db(services_client).find_one, {"_id": ObjectId(user_id)})
    assert services_client.patch("/users/me", json=body, headers=headers).status_code == 422
    assert _call(services_client, _db(services_client).find_one, {"_id": ObjectId(user_id)}) == before


@pytest.mark.parametrize("field", ["adminRole", "speciality"])
def test_a_field_of_another_user_type_is_422(services_client, ada, field):
    _, headers = ada
    response = services_client.patch("/users/me", json={field: "Dean"}, headers=headers)
    assert response.status_code == 422
    assert response.json()["detail"] == [
        {"type": "value_error", "loc": ["body", field], "msg": f"{field} is not a field of a student profile"}
    ]


def test_a_teacher_edits_the_speciality(services_client, alan):
    _, headers = alan
    response = services_client.patch("/users/me", json={"speciality": "Computability"}, headers=headers)
    assert response.status_code == 200
    assert response.json()["speciality"] == "Computability"
    assert services_client.patch("/users/me", json={"major": "Maths"}, headers=headers).status_code == 422
