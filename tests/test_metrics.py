from fastapi.testclient import TestClient


def test_metrics_endpoint_exposes_prometheus_format(client):
    response = client.get("/metrics")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    assert "python_info" in response.text


def test_requests_are_counted_by_route_template(client):
    client.get("/no-such-module/abc")
    text = client.get("/metrics").text
    assert 'handler="none"' in text
    assert "/no-such-module/abc" not in text  # raw paths never become labels


def test_auth_series_exported_at_zero(client):
    text = client.get("/metrics").text
    for name in ("auth_login_total", "auth_refresh_total"):
        for result in ("success", "failure"):
            assert f'{name}{{result="{result}"}}' in text


def test_unhandled_exceptions_are_counted_as_500(app):
    @app.get("/boom/{item_id}")
    async def boom(item_id: str):
        raise RuntimeError("unexpected")

    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.get("/boom/1").status_code == 500
        text = client.get("/metrics").text
    assert 'http_requests_total{handler="/boom/{item_id}",method="GET",status="500"} 1.0' in text
    assert 'http_request_duration_seconds_count{handler="/boom/{item_id}",method="GET"} 1.0' in text


def test_status_codes_are_exact_not_grouped(client):
    client.get("/users/me")  # no token: 401
    text = client.get("/metrics").text
    assert 'handler="/users/me",method="GET",status="401"' in text
    assert 'status="4xx"' not in text


def test_probes_and_scrapes_are_not_counted(client):
    client.get("/health")
    client.get("/health/ready")
    client.get("/metrics")
    text = client.get("/metrics").text
    for handler in ("/health", "/health/ready", "/metrics"):
        assert f'http_requests_total{{handler="{handler}"' not in text


def test_latency_buckets_cover_the_slo_thresholds(client):
    client.get("/no-such-module/abc")
    text = client.get("/metrics").text
    for le in ("0.25", "0.5", "1.0", "2.0"):
        assert f'http_request_duration_seconds_bucket{{handler="none",le="{le}",method="GET"}}' in text
