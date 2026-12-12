"""Posts counters. posts_created_total counts the posts stored by POST /posts."""

from prometheus_client import Counter

CREATED = Counter("posts_created", "Posts created")
