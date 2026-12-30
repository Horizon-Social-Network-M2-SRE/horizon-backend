"""User search (S2-03, #28): ``GET /users?q&type&limit&cursor``.

- Matching: ``q`` is normalized like the stored names (``normalize_name``), then matched as an
  anchored, escaped ``^prefix`` on ``searchKeys`` (multikey index), so any word start matches and
  no regex typed by the user ever runs.
- Order and pages: ``searchName`` then ``_id``. ``nextCursor`` is the opaque position of the last
  item (keyset), so a page never skips or repeats someone when accounts are added in between.
- ``connection``: read from ``connections`` for the whole page in one ``$in`` on ``pairKey``.
"""

import base64
import json
import logging
import re
from typing import Any

from bson import ObjectId
from pydantic import TypeAdapter, ValidationError
from pymongo.asynchronous.database import AsyncDatabase

from app.connections.store import CONNECTIONS, ConnectionStatus, pair_key
from app.models.profile import UserType
from app.users.schemas import ConnectionState, SearchPage, UserSearchResult
from app.users.store import USERS

logger = logging.getLogger(__name__)

_RESULT = TypeAdapter(UserSearchResult)
RESULT_FIELDS = {
    "firstName": 1,
    "lastName": 1,
    "userType": 1,
    "major": 1,
    "adminRole": 1,
    "speciality": 1,
    "avatarUrl": 1,
    "searchName": 1,
}


# A cursor holds the last item's whole searchName: up to 201 characters (two 100-character name parts),
# at most 4 bytes each in UTF-8, plus the id, in base64. 1200 covers every such name. Only names made of
# compatibility characters that NFKD expands several times (e.g. U+FDFA) can go past it.
CURSOR_MAX_LENGTH = 1200


class InvalidCursor(ValueError):
    """The cursor was not made by this API (or was edited)."""


def encode_cursor(search_name: str, user_id: ObjectId) -> str:
    # ensure_ascii=False: an accent-free but non-Latin name (Arabic, Chinese) stays 2 to 3 bytes a
    # character in UTF-8, instead of 6 as a \uXXXX escape.
    data = {"n": search_name, "i": str(user_id)}
    raw = json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[str, ObjectId]:
    """(searchName, _id) of the last item of the previous page. Raises InvalidCursor."""
    try:
        data = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        name, user_id = data["n"], data["i"]
    # ValueError covers binascii.Error, UnicodeDecodeError, JSONDecodeError, and the plain ValueError
    # b64decode raises for a non-ASCII string ("é"): any cursor not made by the API is a 422.
    except (ValueError, TypeError, KeyError) as exc:
        raise InvalidCursor("cursor is not valid") from exc
    if not isinstance(name, str) or not isinstance(user_id, str) or not ObjectId.is_valid(user_id):
        raise InvalidCursor("cursor is not valid")
    return name, ObjectId(user_id)


def search_filter(
    text: str, caller: ObjectId, user_type: UserType | None = None, after: tuple[str, ObjectId] | None = None
) -> dict[str, Any]:
    """MongoDB filter for normalized, non-empty ``text``. The caller is never a result."""
    # re.escape: ".*" or "(a+)+" are searched as those characters, never run as a pattern.
    query: dict[str, Any] = {"searchKeys": {"$regex": "^" + re.escape(text)}, "_id": {"$ne": caller}}
    if user_type is not None:
        query["userType"] = user_type.value
    if after is not None:
        name, last_id = after
        query["$or"] = [{"searchName": {"$gt": name}}, {"searchName": name, "_id": {"$gt": last_id}}]
    return query


def to_result(doc: dict[str, Any], connection: ConnectionState) -> UserSearchResult | None:
    """The row shown for an account, or None for an incomplete one: an account missing a required
    field must not break everyone's list, so it is skipped, loudly."""
    user_id = str(doc["_id"])
    try:
        return _RESULT.validate_python({**doc, "id": user_id, "connection": connection})
    except ValidationError:
        logger.warning("account %s skipped in people results: incomplete profile", user_id)
        return None


async def _connections(db: AsyncDatabase, caller: ObjectId, user_ids: list[ObjectId]) -> dict[str, ConnectionState]:
    """``connection`` of each user id, from the caller's point of view (missing means "none")."""
    keys = {pair_key(caller, user_id): str(user_id) for user_id in user_ids}
    if not keys:
        return {}
    states: dict[str, ConnectionState] = {}
    cursor = db[CONNECTIONS].find(
        {"pairKey": {"$in": list(keys)}}, {"pairKey": 1, "requesterId": 1, "status": 1, "_id": 0}
    )
    async for link in cursor:
        user_id = keys.get(link.get("pairKey"))
        if user_id is None:
            continue
        status = link.get("status")
        if status == ConnectionStatus.ACCEPTED:
            states[user_id] = "connected"
        elif status == ConnectionStatus.PENDING:
            sent = str(link.get("requesterId")) == str(caller)
            states[user_id] = "pending_sent" if sent else "pending_received"
        # rejected (or anything else): "none", the caller may ask again
    return states


async def search_users(
    db: AsyncDatabase,
    caller_id: str,
    text: str,
    user_type: UserType | None,
    limit: int,
    cursor: str | None,
) -> SearchPage:
    """One page of results. ``text`` must already be normalized and non-empty.
    Raises InvalidCursor."""
    caller = ObjectId(caller_id)
    after = decode_cursor(cursor) if cursor else None
    docs = (
        await db[USERS]
        .find(search_filter(text, caller, user_type, after), RESULT_FIELDS)
        .sort([("searchName", 1), ("_id", 1)])
        .limit(limit + 1)  # one more tells whether there is a next page
        .to_list()
    )
    has_more = len(docs) > limit
    docs = docs[:limit]
    states = await _connections(db, caller, [doc["_id"] for doc in docs])

    rows = [to_result(doc, states.get(str(doc["_id"]), "none")) for doc in docs]
    items = [row for row in rows if row is not None]
    next_cursor = encode_cursor(docs[-1]["searchName"], docs[-1]["_id"]) if has_more else None
    return SearchPage(items=items, next_cursor=next_cursor)
