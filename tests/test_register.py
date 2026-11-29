"""S1-07: register stores a hashed password and a lowercase, unique email; login works right after."""

import time

import pytest
from argon2 import PasswordHasher

from app.users.store import USERS

STUDENT = {
    "firstName": "Ada",
    "lastName": "Lovelace",
    "email": "  Ada@Example.COM ",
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


def _register(client, body):
    return client.post("/auth/register", json=body)


def _stored(client, email):
    state = client.app.state
    return client.portal.call(state.db[USERS].find_one, {"email": email})


def test_register_returns_the_account_with_201(services_client):
    response = _register(services_client, STUDENT)
    assert response.status_code == 201
    body = response.json()
    assert body["email"] == "ada@example.com"
    assert body["userType"] == "student"
    assert body["major"] == "Computer Science"
    assert body["firstName"] == "Ada"
    assert len(body["id"]) == 24
    assert "password" not in body
    assert "passwordHash" not in body


def test_register_stores_an_argon2_hash_never_the_password(services_client):
    _register(services_client, STUDENT)
    doc = _stored(services_client, "ada@example.com")
    assert doc["passwordHash"].startswith("$argon2")
    assert PasswordHasher().verify(doc["passwordHash"], STUDENT["password"])
    assert STUDENT["password"] not in str(doc)
    assert "password" not in doc


def test_register_stores_camel_case_fields_for_login_and_search(services_client):
    _register(services_client, TEACHER)
    doc = _stored(services_client, "alan@example.com")
    assert doc["userType"] == "teacher"
    assert doc["speciality"] == "Cryptography"
    assert doc["searchName"] == "alan turing"
    assert doc["createdAt"] is not None
    assert "bio" not in doc  # unset optional fields are not stored as null


def test_duplicate_email_is_rejected_with_409(services_client):
    assert _register(services_client, STUDENT).status_code == 201
    response = _register(services_client, {**STUDENT, "email": "ADA@example.com", "firstName": "Other"})
    assert response.status_code == 409
    assert response.json() == {"detail": "Email already registered"}
    count = services_client.portal.call(services_client.app.state.db[USERS].count_documents, {})
    assert count == 1


def test_unique_index_is_created_at_startup_without_any_register(services_client):
    state = services_client.app.state
    for _ in range(50):  # created by a background task of the lifespan
        if state.user_indexes_ready:
            break
        time.sleep(0.05)
    assert state.user_indexes_ready is True
    indexes = services_client.portal.call(state.db[USERS].index_information)
    assert indexes["email_unique"]["unique"] is True


def test_unique_index_exists_after_first_register(services_client):
    _register(services_client, STUDENT)
    indexes = services_client.portal.call(services_client.app.state.db[USERS].index_information)
    assert indexes["email_unique"]["unique"] is True


@pytest.mark.parametrize("username", ["ada@example.com", "ADA@EXAMPLE.COM", " Ada@Example.com "])
def test_login_works_right_after_register(services_client, username):
    _register(services_client, STUDENT)
    response = services_client.post("/auth/login", data={"username": username, "password": STUDENT["password"]})
    assert response.status_code == 200
    assert "access_token" in response.json()


def test_login_with_wrong_password_after_register_fails(services_client):
    _register(services_client, STUDENT)
    response = services_client.post("/auth/login", data={"username": "ada@example.com", "password": "wrong password"})
    assert response.status_code == 401


def test_invalid_payload_writes_nothing(services_client):
    assert _register(services_client, {**STUDENT, "password": "short"}).status_code == 422
    count = services_client.portal.call(services_client.app.state.db[USERS].count_documents, {})
    assert count == 0


def test_register_is_counted_in_metrics(services_client):
    _register(services_client, STUDENT)
    _register(services_client, STUDENT)
    text = services_client.get("/metrics").text
    assert 'auth_register_total{result="success"}' in text
    assert 'auth_register_total{result="duplicate"}' in text
