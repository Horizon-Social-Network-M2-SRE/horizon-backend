"""The OpenAPI v0 contract (S1-06): register and users routes exist with their schemas, as stubs."""

import json

import pytest

from app.auth.schemas import StudentRegister
from app.auth.tokens import issue_tokens
from app.export_openapi import OPENAPI_FILE, render

USER_ID = "6b0b8e4c90f036645dc31e47"

STUDENT = {
    "firstName": "Ada",
    "lastName": "Lovelace",
    "email": "ada@example.com",
    "password": "correct horse",
    "userType": "student",
    "major": "Computer Science",
}


def test_committed_openapi_json_is_up_to_date():
    assert OPENAPI_FILE.read_text(encoding="utf-8") == render(), "run: python -m app.export_openapi"


def test_register_accepts_the_web_form_payload(client):
    # Valid body: reaches the stub (S1-07 implements it).
    assert client.post("/auth/register", json=STUDENT).status_code == 501


@pytest.mark.parametrize(
    "change",
    [
        {"password": "short"},  # under 8 characters
        {"major": None},  # the type-specific field is required
        {"adminRole": "dean"},  # a field of another user type
        {"userType": "admin"},  # unknown user type
        {"email": "not-an-email"},
    ],
)
def test_register_rejects_invalid_payloads(client, change):
    body = {k: v for k, v in {**STUDENT, **change}.items() if v is not None}
    assert client.post("/auth/register", json=body).status_code == 422


def test_register_keeps_spaces_in_the_password():
    assert StudentRegister.model_validate({**STUDENT, "password": "  spaced pass  "}).password == "  spaced pass  "


@pytest.fixture
def auth_headers(services_client, settings):
    pair = services_client.portal.call(issue_tokens, services_client.app.state.redis, USER_ID, settings)
    return {"Authorization": f"Bearer {pair.access_token}"}


@pytest.mark.parametrize("path", ["/users/me", f"/users/{USER_ID}"])
def test_users_routes_need_a_token(client, path):
    assert client.get(path).status_code == 401


@pytest.mark.parametrize("path", ["/users/me", f"/users/{USER_ID}"])
def test_users_routes_are_stubs_once_signed_in(services_client, auth_headers, path):
    assert services_client.get(path, headers=auth_headers).status_code == 501


def test_user_id_must_be_an_object_id(services_client, auth_headers):
    assert services_client.get("/users/not-an-id", headers=auth_headers).status_code == 422


def test_public_profile_has_no_email():
    components = json.loads(OPENAPI_FILE.read_text(encoding="utf-8"))["components"]["schemas"]
    for name in ("StudentPublic", "StaffPublic", "TeacherPublic"):
        assert "email" not in components[name]["properties"]
    for name in ("StudentMe", "StaffMe", "TeacherMe"):
        assert "email" in components[name]["required"]
