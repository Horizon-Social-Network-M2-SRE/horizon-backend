"""Connections counters. connections_requests_total counts the requests sent (result="sent") and
the ones refused because a link already exists (result="duplicate": pending either way, or
already connected). connections_responses_total counts the answers (accepted, rejected)."""

from prometheus_client import Counter

REQUESTS = Counter("connections_requests", "Connection requests by outcome", ["result"])

# Export every series at 0 from the start, so a rate is defined before the first request.
for _result in ("sent", "duplicate"):
    REQUESTS.labels(_result)

# S2-05: answers to requests (accepted, rejected). Refused answers (not the addressee, already
# answered) are not counted: they change nothing.
RESPONSES = Counter("connections_responses", "Answers to connection requests", ["result"])
for _result in ("accepted", "rejected"):
    RESPONSES.labels(_result)

# After an accept, both users' feeds are marked for a rebuild (their ``built`` marker is deleted), so
# the new connection's earlier posts appear. "error": Redis was down, those feeds catch up at expiry.
FEED_RESETS = Counter("connections_feed_resets", "Feed resets after an accepted request", ["result"])
for _result in ("ok", "error"):
    FEED_RESETS.labels(_result)
