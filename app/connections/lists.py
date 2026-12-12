"""The caller's connections and pending requests (S2-05), one page at a time, newest first.

Each item is the link plus the other person, in the same shape as a search result
(``UserSearchResult``, with ``connection`` from the caller's point of view), so the web shows
them with the same row and Connect button.

Pages are keyset on the link ``_id`` (newest first): ``nextCursor`` is the id of the last item,
so a link created between two pages never makes "Show more" skip or repeat one. The indexes
``addressee_status`` and ``requester_status`` serve every query here.
"""

import logging
from typing import Any, Literal

from bson import ObjectId
from pydantic import TypeAdapter, ValidationError
from pymongo.asynchronous.database import AsyncDatabase

from app.connections.schemas import ConnectionItem, ConnectionsPage, connection_out
from app.connections.store import CONNECTIONS, ConnectionStatus
from app.users.schemas import UserSearchResult
from app.users.store import USERS

logger = logging.getLogger(__name__)

# What a person row shows: the same fields as a search result (app/users/search.py).
_PERSON_FIELDS = {
    "firstName": 1,
    "lastName": 1,
    "userType": 1,
    "major": 1,
    "adminRole": 1,
    "speciality": 1,
    "avatarUrl": 1,
}
_PERSON = TypeAdapter(UserSearchResult)

Direction = Literal["received", "sent"]


def _other(link: dict[str, Any], caller: ObjectId) -> ObjectId:
    return link["addresseeId"] if link["requesterId"] == caller else link["requesterId"]


def _state(link: dict[str, Any], caller: ObjectId) -> str:
    if link["status"] == ConnectionStatus.ACCEPTED:
        return "connected"
    return "pending_sent" if link["requesterId"] == caller else "pending_received"


async def _page(db: AsyncDatabase, caller: ObjectId, query: dict, limit: int, after: str | None) -> ConnectionsPage:
    if after is not None:
        query = {"$and": [query, {"_id": {"$lt": ObjectId(after)}}]}
    links = await db[CONNECTIONS].find(query).sort("_id", -1).limit(limit + 1).to_list()
    has_more = len(links) > limit
    links = links[:limit]

    others = [_other(link, caller) for link in links]
    people = {doc["_id"]: doc async for doc in db[USERS].find({"_id": {"$in": others}}, _PERSON_FIELDS)}
    items = []
    for link, other in zip(links, others, strict=True):
        doc = people.get(other)
        if doc is None:
            # The other account was deleted: nothing to show, and nothing to connect with.
            logger.warning("link %s skipped: account %s not found", link["_id"], other)
            continue
        try:
            person = _PERSON.validate_python({**doc, "id": str(other), "connection": _state(link, caller)})
        except ValidationError:
            # Same rule as search: one incomplete profile must not break the whole list.
            logger.warning("link %s skipped: account %s has an incomplete profile", link["_id"], other)
            continue
        items.append(ConnectionItem(**connection_out(link).model_dump(), user=person))
    return ConnectionsPage(items=items, next_cursor=str(links[-1]["_id"]) if has_more else None)


async def list_connections(db: AsyncDatabase, caller_id: str, limit: int, after: str | None) -> ConnectionsPage:
    """The caller's accepted links, whoever asked."""
    caller = ObjectId(caller_id)
    accepted = ConnectionStatus.ACCEPTED.value
    query = {"$or": [{"requesterId": caller, "status": accepted}, {"addresseeId": caller, "status": accepted}]}
    return await _page(db, caller, query, limit, after)


async def list_requests(
    db: AsyncDatabase, caller_id: str, direction: Direction, limit: int, after: str | None
) -> ConnectionsPage:
    """The caller's pending requests: ``received`` (to answer) or ``sent`` (waiting). Only the
    caller's own: the query is always on their id. A rejected request is in neither list."""
    caller = ObjectId(caller_id)
    side = "addresseeId" if direction == "received" else "requesterId"
    return await _page(db, caller, {side: caller, "status": ConnectionStatus.PENDING.value}, limit, after)
