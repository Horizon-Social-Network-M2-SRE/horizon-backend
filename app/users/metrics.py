"""Users counters. users_profile_cache_total shows how often profile reads hit Redis."""

from prometheus_client import Counter

PROFILE_CACHE = Counter("users_profile_cache", "Profile reads by cache result", ["result"])

# Export both series at 0 from the start so the hit ratio is defined before the first read.
for _result in ("hit", "miss"):
    PROFILE_CACHE.labels(_result)
