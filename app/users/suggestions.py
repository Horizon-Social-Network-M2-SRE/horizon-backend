"""People to connect with (#83): ``GET /users/suggestions?limit``.

Three sources, read in this order until ``limit`` people are found, newest account first in each:

1. people connected with the caller's connections, the most shared connections first;
2. people of the same type with the same major, speciality or role (case and accents ignored);
3. the newest accounts.

Never suggested: the caller, and anyone with a link to them, whatever its status. A rejected link
reads as "none" in search, where the caller looks for that person; here it would be nagging.

Every source is read through an index (``addressee_status``, ``requester_status``, the
``same_*`` indexes of ``users``, ``_id``) and only as far as needed: an account that was deleted or
has an incomplete profile is passed over and the next one takes its place.
"""

from collections.abc import AsyncIterable
from typing import Any

from bson import ObjectId
from pymongo.asynchronous.database import AsyncDatabase

from app.connections.store import CONNECTIONS, ConnectionStatus
from app.users.profiles import TYPE_FIELD
from app.users.schemas import Suggestions, UserSearchResult
from app.users.search import RESULT_FIELDS, to_result
from app.users.store import FIELD_COLLATION, USERS

# Shared connections are counted over the caller's latest accepted links only, so one very
# connected account cannot make its own request read the whole collection.
MAX_CONNECTIONS_READ = 500


async def _links(db: AsyncDatabase, caller: ObjectId) -> tuple[list[ObjectId], list[ObjectId]]:
    """(everyone with a link to the caller, those connected with them), latest link first."""
    links = (
        await db[CONNECTIONS]
        .find(
            {"$or": [{"requesterId": caller}, {"addresseeId": caller}]},
            {"requesterId": 1, "addresseeId": 1, "status": 1},
        )
        .sort("_id", -1)
        .to_list()
    )
    linked, connected = [], []
    for link in links:
        other = link["addresseeId"] if link["requesterId"] == caller else link["requesterId"]
        linked.append(other)
        if link["status"] == ConnectionStatus.ACCEPTED:
            connected.append(other)
    return linked, connected


def shared_connections_pipeline(connected: list[ObjectId], excluded: list[ObjectId]) -> list[dict[str, Any]]:
    """Accounts connected with ``connected``, the most shared first, as ``users`` documents.
    The accounts are looked up one by one after the sort, so only those really read cost anything."""
    accepted = ConnectionStatus.ACCEPTED.value
    return [
        {
            "$match": {
                "$or": [
                    {"requesterId": {"$in": connected}, "status": accepted},
                    {"addresseeId": {"$in": connected}, "status": accepted},
                ]
            }
        },
        # A link between two of the caller's connections gives one of them: excluded just below.
        {"$project": {"other": {"$cond": [{"$in": ["$requesterId", connected]}, "$addresseeId", "$requesterId"]}}},
        {"$match": {"other": {"$nin": excluded}}},
        {"$group": {"_id": "$other", "shared": {"$sum": 1}}},
        {"$sort": {"shared": -1, "_id": -1}},
        {
            "$lookup": {
                "from": USERS,
                "localField": "_id",
                "foreignField": "_id",
                "pipeline": [{"$project": RESULT_FIELDS}],
                "as": "account",
            }
        },
        {"$unwind": "$account"},  # no account any more: the row disappears here
        {"$replaceRoot": {"newRoot": "$account"}},
    ]


async def suggest_people(db: AsyncDatabase, caller_id: str, limit: int) -> Suggestions:
    """Up to ``limit`` people the caller may want to connect with, best first, no one twice."""
    caller = ObjectId(caller_id)
    linked, connected = await _links(db, caller)
    excluded = [caller, *linked]
    items: list[UserSearchResult] = []

    async def take(docs: AsyncIterable[dict[str, Any]]) -> None:
        async for doc in docs:
            excluded.append(doc["_id"])  # shown or incomplete: the next sources skip it
            if (person := to_result(doc, "none")) is not None:
                items.append(person)
                if len(items) == limit:
                    return

    if connected:
        pipeline = shared_connections_pipeline(connected[:MAX_CONNECTIONS_READ], excluded)
        async with await db[CONNECTIONS].aggregate(pipeline, batchSize=limit) as shared:
            await take(shared)

    if len(items) < limit:
        me = await db[USERS].find_one({"_id": caller}, RESULT_FIELDS) or {}
        field = TYPE_FIELD.get(me.get("userType", ""))
        if field and me.get(field):
            same = {field: me[field], "userType": me["userType"], "_id": {"$nin": excluded}}
            async with (
                db[USERS].find(same, RESULT_FIELDS, batch_size=limit).sort("_id", -1).collation(FIELD_COLLATION)
            ) as same_field:
                await take(same_field)

    if len(items) < limit:
        # An ObjectId starts with its creation time: _id order is account age, with no extra index.
        others = {"_id": {"$nin": excluded}}
        async with db[USERS].find(others, RESULT_FIELDS, batch_size=limit).sort("_id", -1) as newest:
            await take(newest)

    return Suggestions(items=items)
