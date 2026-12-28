"""Posts counters. posts_created_total counts the posts stored by POST /posts, posts_shared_total the new
reposts (POST /posts/{postId}/share). A share that was already there counts in neither."""

from prometheus_client import Counter

CREATED = Counter("posts_created", "Posts created")
SHARED = Counter("posts_shared", "Reposts created")
