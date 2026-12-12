"""The ``posts`` collection: names shared by the posts routes (S3-01), the fan-out (S3-02) and the
feed (S3-03), so all three read and write the same documents.

Proposed by S3-03, to be confirmed by S3-01. A post is::

    {"_id": ObjectId, "authorId": ObjectId, "text": str, "createdAt": datetime (UTC)}

The feed rebuild reads the newest posts of a set of authors, so S3-01 should create the index
``[("authorId", 1), ("createdAt", -1)]``.
"""

POSTS = "posts"
