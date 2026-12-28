"""The ``comments`` collection (S4-02), flat comments under a post:
``{"_id": ObjectId, "postId": ObjectId, "authorId": ObjectId, "text": str, "createdAt": datetime (UTC)}``.

Read oldest first, one page at a time, keyset on ``_id`` (the cursor is the last id of the page), so a
comment added or deleted between two pages never makes the next one skip or repeat another. The index
``post_oldest`` (``postId 1, _id 1``) serves exactly that query.

``commentCount`` is on the post: the routes move it with ``app.posts.store.change_count``.
"""

import logging
from typing import Any

from bson import ObjectId
from fastapi import FastAPI
from pymongo.asynchronous.database import AsyncDatabase

from app.interactions.schemas import CommentsPage, comment_out
from app.posts.store import find_authors, now_ms

logger = logging.getLogger(__name__)

COMMENTS = "comments"
POST_OLDEST_INDEX = "post_oldest"


async def ensure_comment_indexes(db: AsyncDatabase) -> None:
    """Idempotent."""
    await db[COMMENTS].create_index([("postId", 1), ("_id", 1)], name=POST_OLDEST_INDEX)


async def ensure_comment_indexes_at_startup(app: FastAPI) -> None:
    """Best effort, in the background like the other indexes. On failure, the first comment makes it."""
    try:
        await ensure_comment_indexes(app.state.db)
    except Exception as exc:  # noqa: BLE001 - any failure only means add_comment creates it later
        logger.warning("comments index not created at startup, the first comment will retry: %s", exc)
        return
    app.state.comment_indexes_ready = True


async def add_comment(app: FastAPI, post_id: ObjectId, author_id: ObjectId, text: str) -> dict[str, Any]:
    """Stores the comment and returns the stored document."""
    db: AsyncDatabase = app.state.db
    if not getattr(app.state, "comment_indexes_ready", False):
        await ensure_comment_indexes(db)
        app.state.comment_indexes_ready = True
    doc = {"postId": post_id, "authorId": author_id, "text": text, "createdAt": now_ms()}
    result = await db[COMMENTS].insert_one(doc)
    return {"_id": result.inserted_id, **doc}


async def list_comments(db: AsyncDatabase, post_id: ObjectId, limit: int, after: str | None) -> CommentsPage:
    """One page, oldest first. A comment whose author's account is gone is left out, like a post."""
    query: dict[str, Any] = {"postId": post_id}
    if after is not None:
        query["_id"] = {"$gt": ObjectId(after)}
    docs = await db[COMMENTS].find(query).sort("_id", 1).limit(limit + 1).to_list()
    has_more = len(docs) > limit
    docs = docs[:limit]
    authors = await find_authors(db, {doc["authorId"] for doc in docs})
    items = [comment_out(doc, authors[doc["authorId"]]) for doc in docs if doc["authorId"] in authors]
    return CommentsPage(items=items, next_cursor=str(docs[-1]["_id"]) if has_more else None)


async def find_comment(db: AsyncDatabase, post_id: str, comment_id: str) -> dict[str, Any] | None:
    return await db[COMMENTS].find_one({"_id": ObjectId(comment_id), "postId": ObjectId(post_id)})


async def remove_comment(db: AsyncDatabase, comment_id: ObjectId) -> bool:
    """True if it was removed, False if another request already did."""
    return (await db[COMMENTS].delete_one({"_id": comment_id})).deleted_count == 1
