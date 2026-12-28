"""The ``likes`` collection (S4-01): ``{"postId": ObjectId, "userId": ObjectId, "createdAt": datetime (UTC)}``.

One document per user and post. The unique index ``postId 1, userId 1`` is what makes a second like
impossible, also when two requests arrive together, so a like is never stored before the index exists.

Only this collection is written here. The post's ``likeCount`` belongs to ``app.posts.store``
(``change_count``), and the route moves it only when ``add_like`` or ``remove_like`` returns True.
"""

import logging
from datetime import UTC, datetime
from typing import Any

from bson import ObjectId
from fastapi import FastAPI
from pymongo.asynchronous.database import AsyncDatabase
from pymongo.errors import DuplicateKeyError

logger = logging.getLogger(__name__)

LIKES = "likes"
ONE_LIKE_INDEX = "one_like_per_user"


async def ensure_like_indexes(db: AsyncDatabase) -> None:
    """Idempotent."""
    await db[LIKES].create_index([("postId", 1), ("userId", 1)], unique=True, name=ONE_LIKE_INDEX)


async def ensure_like_indexes_at_startup(app: FastAPI) -> None:
    """Best effort, in the background like the other indexes. On failure, the first like makes it."""
    try:
        await ensure_like_indexes(app.state.db)
    except Exception as exc:  # noqa: BLE001 - any failure only means add_like creates it later
        logger.warning("likes index not created at startup, the first like will retry: %s", exc)
        return
    app.state.like_indexes_ready = True


async def add_like(app: FastAPI, post_id: ObjectId, user_id: str) -> bool:
    """True if the like was stored, False if this user already liked the post."""
    db: AsyncDatabase = app.state.db
    if not getattr(app.state, "like_indexes_ready", False):
        await ensure_like_indexes(db)
        app.state.like_indexes_ready = True
    doc: dict[str, Any] = {"postId": post_id, "userId": ObjectId(user_id), "createdAt": datetime.now(UTC)}
    try:
        await db[LIKES].insert_one(doc)
    except DuplicateKeyError:
        return False
    return True


async def remove_like(db: AsyncDatabase, post_id: ObjectId, user_id: str) -> bool:
    """True if a like was removed, False if there was none."""
    result = await db[LIKES].delete_one({"postId": post_id, "userId": ObjectId(user_id)})
    return result.deleted_count == 1


async def liked_among(db: AsyncDatabase, user_id: str, post_ids: list[ObjectId]) -> set[ObjectId]:
    """Which of these posts the user likes, in one query."""
    if not post_ids:
        return set()
    query = {"postId": {"$in": post_ids}, "userId": ObjectId(user_id)}
    return {like["postId"] async for like in db[LIKES].find(query, {"_id": 0, "postId": 1})}
