"""The API contract (S1-06, users routes implemented in S2-02): routes exist with their schemas."""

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


def test_register_accepts_the_web_form_payload(services_client):
    assert services_client.post("/auth/register", json=STUDENT).status_code == 201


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
def test_users_routes_are_implemented_once_signed_in(services_client, auth_headers, path):
    # USER_ID has no account in the test database: implemented routes answer 404, not 501.
    assert services_client.get(path, headers=auth_headers).status_code == 404


def test_user_id_must_be_an_object_id(services_client, auth_headers):
    assert services_client.get("/users/not-an-id", headers=auth_headers).status_code == 422


def test_public_profile_has_no_email():
    components = json.loads(OPENAPI_FILE.read_text(encoding="utf-8"))["components"]["schemas"]
    for name in ("StudentPublic", "StaffPublic", "TeacherPublic"):
        assert "email" not in components[name]["properties"]
    for name in ("StudentMe", "StaffMe", "TeacherMe"):
        assert "email" in components[name]["required"]


# Auth routes that answer 401 document it, so the web client can handle it (#26).
AUTH_401 = [("post", "/auth/login"), ("post", "/auth/refresh"), ("get", "/auth/me")]


@pytest.mark.parametrize(("method", "path"), AUTH_401)
def test_auth_401_is_in_the_contract(method, path):
    paths = json.loads(OPENAPI_FILE.read_text(encoding="utf-8"))["paths"]
    error = paths[path][method]["responses"]["401"]
    assert error["content"]["application/json"]["schema"] == {"$ref": "#/components/schemas/ErrorResponse"}


def test_logout_never_answers_401():
    paths = json.loads(OPENAPI_FILE.read_text(encoding="utf-8"))["paths"]
    assert "401" not in paths["/auth/logout"]["post"]["responses"]


def test_login_answers_the_documented_401(services_client):
    services_client.post("/auth/register", json=STUDENT)
    response = services_client.post("/auth/login", data={"username": STUDENT["email"], "password": "wrong password"})
    assert response.status_code == 401
    assert response.json() == {"detail": "Incorrect email or password"}


def test_refresh_without_a_cookie_answers_the_documented_401(client):
    response = client.post("/auth/refresh")
    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid refresh token"}


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer not-a-token"}])
def test_me_answers_the_documented_401(client, headers):
    response = client.get("/auth/me", headers=headers)
    assert response.status_code == 401
    assert set(response.json()) == {"detail"}


def test_me_documents_the_503_of_the_session_check():
    responses = json.loads(OPENAPI_FILE.read_text(encoding="utf-8"))["paths"]["/auth/me"]["get"]["responses"]
    assert responses["503"]["content"]["application/json"]["schema"] == {"$ref": "#/components/schemas/ErrorResponse"}


def test_readiness_documents_its_503():
    # Kubernetes and the smoke tests read it: the 503 body has the same shape as the 200.
    responses = json.loads(OPENAPI_FILE.read_text(encoding="utf-8"))["paths"]["/health/ready"]["get"]["responses"]
    ref = {"$ref": "#/components/schemas/Readiness"}
    assert responses["200"]["content"]["application/json"]["schema"] == ref
    assert responses["503"]["content"]["application/json"]["schema"] == ref


def test_the_live_events_are_in_the_contract():
    """S3-09: OpenAPI has no WebSocket operations, so the events and /ws are added by hand."""
    contract = json.loads(OPENAPI_FILE.read_text(encoding="utf-8"))
    schemas = contract["components"]["schemas"]
    assert set(schemas["FeedPostEvent"]["required"]) == {"type", "postId", "authorId", "createdAt"}
    assert schemas["FeedPostEvent"]["properties"]["type"]["const"] == "feed.post"
    assert schemas["ResyncEvent"]["required"] == ["type"]
    assert schemas["ResyncEvent"]["properties"]["type"]["const"] == "resync"
    refs = {event["$ref"] for event in schemas["LiveEvent"]["oneOf"]}
    assert refs == {"#/components/schemas/FeedPostEvent", "#/components/schemas/ResyncEvent"}
    socket = contract["x-websocket"]["/ws"]
    assert socket["message"] == {"$ref": "#/components/schemas/LiveEvent"}
    assert socket["subprotocol"] == "horizon.v1"
    assert set(socket["closeCodes"]) == {"4401", "1013", "1001"}


def test_the_contract_version():
    assert json.loads(OPENAPI_FILE.read_text(encoding="utf-8"))["info"]["version"] == "2.0.0"
