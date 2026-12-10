"""Users counters. users_profile_cache_total shows how often profile reads hit Redis;
users_search_total how many searches found someone (results) or nobody (empty).

result="error": Redis did not answer (read, write or invalidation); the request went on
without the cache.
"""

from prometheus_client import Counter

PROFILE_CACHE = Counter("users_profile_cache", "Profile reads by cache result", ["result"])

# Export every series at 0 from the start so the hit ratio is defined before the first read.
for _result in ("hit", "miss", "error"):
    PROFILE_CACHE.labels(_result)

SEARCHES = Counter("users_search", "User searches by outcome", ["result"])
for _result in ("results", "empty"):
    SEARCHES.labels(_result)
