"""Prometheus /metrics endpoint (S2-09), with prometheus-fastapi-instrumentator.

HTTP series, labelled by route template (`handler`), method and exact status:

- `http_requests_total{handler,method,status}`: availability SLIs (5xx / all).
- `http_request_duration_seconds{handler,method}`: latency SLIs; the buckets include the
  thresholds of the SLO drafts (horizon-infrastructure/slo).
- `http_request_duration_highr_seconds`: all routes together, fine buckets, for percentiles.
- `http_request_size_bytes`, `http_response_size_bytes` by handler.

Plus the default process and Python metrics and the module counters (auth, users, ...).
"""

from fastapi import FastAPI
from prometheus_fastapi_instrumentator import Instrumentator, metrics

# Probes and scrapes would drown the user traffic in the SLIs.
EXCLUDED_HANDLERS = ["^/metrics$", "^/health$", "^/health/ready$"]

LATENCY_BUCKETS = (0.05, 0.1, 0.25, 0.5, 1.0, 2.0, 5.0)

# Built once: create_app() runs for every test app, and a second registration of the same series
# in the global registry would fail.
_HTTP_METRICS = metrics.default(latency_lowr_buckets=LATENCY_BUCKETS)


def setup_metrics(app: FastAPI) -> None:
    Instrumentator(
        # Exact codes (401, 409, 503...), not 2xx/4xx/5xx: the SLOs tell a refused login from an outage.
        should_group_status_codes=False,
        # A path that matches no route is labelled "none": raw paths never become labels.
        should_group_untemplated=True,
        excluded_handlers=EXCLUDED_HANDLERS,
    ).add(_HTTP_METRICS).instrument(app).expose(app, include_in_schema=False)
