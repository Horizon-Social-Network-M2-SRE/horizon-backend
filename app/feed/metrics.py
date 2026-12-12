"""Feed counters. feed_read_total{source} shows how often a feed is served from Redis (cache) or had
to be rebuilt from MongoDB first (rebuilt): many rebuilds mean the TTL or the fan-out is wrong."""

from prometheus_client import Counter

FEED_READS = Counter("feed_read", "Feed reads by source", ["source"])

# Export both series at 0 from the start so the rebuild ratio is defined before the first read.
for _source in ("cache", "rebuilt"):
    FEED_READS.labels(_source)
