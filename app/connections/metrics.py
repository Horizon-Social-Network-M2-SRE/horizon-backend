"""Connections counters. connections_requests_total counts the requests sent (result="sent") and
the ones refused because a link already exists (result="duplicate": pending either way, or
already connected)."""

from prometheus_client import Counter

REQUESTS = Counter("connections_requests", "Connection requests by outcome", ["result"])

# Export every series at 0 from the start, so a rate is defined before the first request.
for _result in ("sent", "duplicate"):
    REQUESTS.labels(_result)
