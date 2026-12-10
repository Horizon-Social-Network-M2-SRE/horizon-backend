"""Profiles read from the ``users`` collection, behind a Redis cache (S2-02).

The cache holds the caller's view of an account (``UserMe``, with the email) under
``profile:<id>`` for ``PROFILE_CACHE_TTL_SECONDS``. ``GET /users/{id}`` reads the same
entry and drops the email (``UserPublic``). An edit deletes the entry, so the next read
goes back to MongoDB.

Redis is only a cache: if it is down or slow, reads go to MongoDB and edits still apply
(counted as ``users_profile_cache_total{result="error"}``). An entry that could not be
deleted after an edit expires on its own within ``PROFILE_CACHE_TTL_SECONDS``.
"""

import logging
from typing import Any

from bson import ObjectId
from pydantic import TypeAdapter
from pymongo.asynchronous.database import AsyncDatabase
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.users.metrics import PROFILE_CACHE
from app.users.schemas import ProfileUpdate, UserMe, UserPublic
from app.users.store import USERS, search_fields

PROFILE_CACHE_TTL_SECONDS = 300

_USER_ME: TypeAdapter[UserMe] = TypeAdapter(UserMe)
_USER_PUBLIC: TypeAdapter[UserPublic] = TypeAdapter(UserPublic)

# The one field each user type may carry (alias as stored in MongoDB).
TYPE_FIELD = {"student": "major", "staff": "adminRole", "teacher": "speciality"}

# Name changes are retried when another edit changed the name in between (see update_profile).
_NAME_UPDATE_ATTEMPTS = 3

logger = logging.getLogger(__name__)


class ProfileNotFound(Exception):
    """No account with this id."""


class FieldNotForUserType(Exception):
    """The edit sets the type-specific field of another user type."""

    def __init__(self, field: str, user_type: str) -> None:
        super().__init__(f"{field} is not a field of a {user_type} profile")
        self.field = field
        self.user_type = user_type


def cache_key(user_id: str) -> str:
    return f"profile:{user_id}"


def _object_id(user_id: str) -> ObjectId:
    if not ObjectId.is_valid(user_id):
        raise ProfileNotFound(user_id)
    return ObjectId(user_id)


def _to_me(doc: dict[str, Any]) -> UserMe:
    return _USER_ME.validate_python({**doc, "id": str(doc["_id"])})


def _cache_error(action: str, key: str, exc: RedisError) -> None:
    PROFILE_CACHE.labels("error").inc()
    logger.warning("profile cache %s failed for %s, going on without the cache: %r", action, key, exc)


async def load_me(db: AsyncDatabase, redis: Redis, user_id: str) -> UserMe:
    """The account with its email, from the cache or MongoDB. Raises ProfileNotFound."""
    key = cache_key(user_id)
    try:
        cached = await redis.get(key)
    except RedisError as exc:
        _cache_error("read", key, exc)  # Redis down: answer from MongoDB, like a miss
        cached = None
    else:
        if cached is not None:
            PROFILE_CACHE.labels("hit").inc()
            return _USER_ME.validate_json(cached)
        PROFILE_CACHE.labels("miss").inc()
    doc = await db[USERS].find_one({"_id": _object_id(user_id)})
    if doc is None:
        raise ProfileNotFound(user_id)  # not cached: an account created later must show at once
    me = _to_me(doc)
    try:
        await redis.set(key, _USER_ME.dump_json(me, by_alias=True), ex=PROFILE_CACHE_TTL_SECONDS)
    except RedisError as exc:
        _cache_error("write", key, exc)
    return me


async def load_public(db: AsyncDatabase, redis: Redis, user_id: str) -> UserPublic:
    """Another user's profile, without the email. Raises ProfileNotFound."""
    me = await load_me(db, redis, user_id)
    return _USER_PUBLIC.validate_python(me.model_dump(exclude={"email"}))


def _changes(update: ProfileUpdate, user_type: str) -> tuple[dict[str, Any], list[str]]:
    """($set, $unset) for the fields the request sent. bio and avatarUrl sent as null are removed."""
    sent = update.model_dump(by_alias=True, exclude_unset=True)
    for field in TYPE_FIELD.values():
        if field in sent and field != TYPE_FIELD[user_type]:
            raise FieldNotForUserType(field, user_type)
    to_set = {k: v for k, v in sent.items() if v is not None}
    to_unset = [k for k, v in sent.items() if v is None]  # only bio / avatarUrl can be null (schema)
    return to_set, to_unset


async def update_profile(db: AsyncDatabase, redis: Redis, user_id: str, update: ProfileUpdate) -> UserMe:
    """Apply an edit and drop the cached profile. Raises ProfileNotFound, FieldNotForUserType."""
    oid = _object_id(user_id)
    for _ in range(_NAME_UPDATE_ATTEMPTS):
        current = await db[USERS].find_one({"_id": oid})
        if current is None:
            raise ProfileNotFound(user_id)
        to_set, to_unset = _changes(update, current["userType"])
        query: dict[str, Any] = {"_id": oid}
        if "firstName" in to_set or "lastName" in to_set:
            first = to_set.get("firstName", current["firstName"])
            last = to_set.get("lastName", current["lastName"])
            to_set |= search_fields(first, last)  # same rule as register
            # Only if the name is still the one read above, so the search fields never mix two edits.
            query |= {"firstName": current["firstName"], "lastName": current["lastName"]}
        if not to_set and not to_unset:
            return _to_me(current)
        operations: dict[str, Any] = {}
        if to_set:
            operations["$set"] = to_set
        if to_unset:
            operations["$unset"] = dict.fromkeys(to_unset, "")
        result = await db[USERS].update_one(query, operations)
        if result.matched_count == 1:
            break
    else:
        raise RuntimeError(f"profile {user_id}: the name kept changing during the edit")
    try:
        await redis.delete(cache_key(user_id))
    except RedisError as exc:
        # The edit is saved; a stale entry, if Redis kept one, expires within the TTL.
        _cache_error("invalidation", cache_key(user_id), exc)
    updated = await db[USERS].find_one({"_id": oid})
    if updated is None:
        raise ProfileNotFound(user_id)
    return _to_me(updated)
