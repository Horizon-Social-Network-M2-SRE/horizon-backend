"""/docs must work both behind the gateway (root path /api) and when the API is called directly."""

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def gateway_client(app):
    # As uvicorn with --root-path /api (UVICORN_ROOT_PATH in the image) behind Traefik.
    with TestClient(app, root_path="/api") as c:
        yield c


def _token_url(schema: dict) -> str:
    return schema["components"]["securitySchemes"]["OAuth2PasswordBearer"]["flows"]["password"]["tokenUrl"]


def test_docs_load_the_schema_through_the_gateway(gateway_client):
    assert "url: '/api/openapi.json'" in gateway_client.get("/docs").text


def test_try_it_out_calls_the_api_through_the_gateway(gateway_client):
    assert gateway_client.get("/openapi.json").json()["servers"] == [{"url": "/api"}]


def test_routes_are_served_behind_the_root_path(gateway_client):
    assert gateway_client.get("/health").status_code == 200


def test_direct_docs_use_unprefixed_urls(client):
    assert "url: '/openapi.json'" in client.get("/docs").text
    assert "servers" not in client.get("/openapi.json").json()


def test_authorize_token_url_is_relative_to_the_docs_page(client):
    # Swagger UI resolves it against /api/docs or /docs: an absolute /auth/login would miss the gateway.
    assert _token_url(client.get("/openapi.json").json()) == "auth/login"
