"""The ``posts`` collection (S3-01): names shared by the posts routes, the fan-out (S3-02) and the
feed (S3-03), so all three read and write the same documents.

A post is ``{"_id": ObjectId, "authorId": ObjectId, "text": str, "createdAt": datetime (UTC)}``
(agreed with S3-03 on #49). ``text`` is checked by the route (trimmed, 1 to 1000 characters).
``likeCount`` and ``commentCount`` (#73) appear with the first like or comment; missing means 0.

Index ``authorId 1, createdAt -1, _id -1``: the feed rebuild reads the newest posts of a set of
authors sorted on ``createdAt -1, _id -1``, and MongoDB merges the per-author ranges in that order
without sorting in memory. A profile's own posts use the same index.
"""

import logging
from datetime import UTC, datetime
from typing import Any, Literal

from bson import ObjectId
from fastapi import FastAPI
from pymongo import ReturnDocument
from pymongo.asynchronous.database import AsyncDatabase

from app.connections.store import CONNECTIONS, ConnectionStatus, pair_key
from app.interactions.likes import liked_among
from app.posts.schemas import Post, post_out
from app.users.store import USERS

logger = logging.getLogger(__name__)

POSTS = "posts"
AUTHOR_NEWEST_INDEX = "author_newest"

# What a post shows of its author (``PostAuthor``).
_AUTHOR_FIELDS = {"firstName": 1, "lastName": 1, "avatarUrl": 1}


async def ensure_post_indexes(db: AsyncDatabase) -> None:
    """Idempotent."""
    await db[POSTS].create_index([("authorId", 1), ("createdAt", -1), ("_id", -1)], name=AUTHOR_NEWEST_INDEX)


async def ensure_post_indexes_at_startup(app: FastAPI) -> None:
    """Best effort, in the background like the other indexes: a MongoDB that is not up yet never
    delays startup. On failure, the first post created makes the index (``create_post``)."""
    try:
        await ensure_post_indexes(app.state.db)
    except Exception as exc:  # noqa: BLE001 - any failure only means create_post creates it later
        logger.warning("posts index not created at startup, the first post will retry: %s", exc)
        return
    app.state.post_indexes_ready = True


def now_ms() -> datetime:
    """Now, to the millisecond: what MongoDB keeps, so the 201 shows what a later read returns."""
    now = datetime.now(UTC)
    return now.replace(microsecond=now.microsecond // 1000 * 1000)


async def create_post(app: FastAPI, author_id: str, text: str) -> dict[str, Any]:
    """Stores the post and returns the stored document. The route then hands it to the fan-out
    (``app.feed.fanout``, S3-02), which adds it to the feeds."""
    db: AsyncDatabase = app.state.db
    if not getattr(app.state, "post_indexes_ready", False):
        await ensure_post_indexes(db)
        app.state.post_indexes_ready = True
    doc = {"authorId": ObjectId(author_id), "text": text, "createdAt": now_ms()}
    result = await db[POSTS].insert_one(doc)
    return {"_id": result.inserted_id, **doc}


async def _connected(db: AsyncDatabase, user_a: ObjectId, user_b: ObjectId) -> bool:
    link = await db[CONNECTIONS].find_one(
        {"pairKey": pair_key(user_a, user_b), "status": ConnectionStatus.ACCEPTED.value}, {"_id": 1}
    )
    return link is not None


async def find_visible_post(db: AsyncDatabase, reader_id: str, post_id: str) -> dict[str, Any] | None:
    """The post, if ``reader_id`` may read it: its author, or an accepted connection of the author.

    None otherwise, exactly as for a post that does not exist, so nobody learns that it exists."""
    post = await db[POSTS].find_one({"_id": ObjectId(post_id)})
    if post is None:
        return None
    reader = ObjectId(reader_id)
    if post["authorId"] == reader or await _connected(db, post["authorId"], reader):
        return post
    return None


async def change_count(
    db: AsyncDatabase, post_id: ObjectId, counter: Literal["likeCount", "commentCount"], by: int
) -> int:
    """Moves a post's counter by ``by`` (atomic) and returns its value. 0 only reads it: call with the
    number of likes or comments really stored or removed, so a repeated call never moves it.

    A like and its unlike sent together can reach the counter in the other order: it is -1 for a moment,
    then 0 again. That moment reads as 0 here and in ``post_out``."""
    if by:
        post = await db[POSTS].find_one_and_update(
            {"_id": post_id}, {"$inc": {counter: by}}, {counter: 1}, return_document=ReturnDocument.AFTER
        )
    else:
        post = await db[POSTS].find_one({"_id": post_id}, {counter: 1})
    return max(0, (post or {}).get(counter, 0))


async def find_author(db: AsyncDatabase, user_id: str) -> dict[str, Any] | None:
    """The fields of ``user_id`` that a post shows (``PostAuthor``), or None if the account is gone."""
    return await db[USERS].find_one({"_id": ObjectId(user_id)}, _AUTHOR_FIELDS)


async def find_authors(db: AsyncDatabase, user_ids: set[ObjectId]) -> dict[ObjectId, dict[str, Any]]:
    """``find_author`` for many accounts, in one query (``$in``). An account that is gone is missing."""
    if not user_ids:
        return {}
    return {a["_id"]: a async for a in db[USERS].find({"_id": {"$in": list(user_ids)}}, _AUTHOR_FIELDS)}


async def with_authors(db: AsyncDatabase, docs: list[dict[str, Any]], reader_id: str) -> list[Post]:
    """The posts with their authors, in the order given, as ``reader_id`` sees them (``likedByMe``).
    One query for all the authors (``$in``), and one for the reader's likes.

    A post whose author no longer exists is left out: there is no name to show, and the account's
    posts are gone with it. The feed (#49) hydrates its page with this too."""
    authors = await find_authors(db, {doc["authorId"] for doc in docs})
    shown = [doc for doc in docs if doc["authorId"] in authors]
    liked = await liked_among(db, reader_id, [doc["_id"] for doc in shown])
    return [post_out(doc, authors[doc["authorId"]], doc["_id"] in liked) for doc in shown]
