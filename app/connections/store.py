"""The ``connections`` collection: names shared by search (S2-03) and the connections routes
(S2-04, S2-05), so both read and write the same documents.

A document links two accounts: ``requesterId``, ``addresseeId``, ``pairKey``, ``status`` and
``createdAt`` (project plan, data model). ``pairKey`` is the same whichever account asked first,
so a unique index on it allows one link per pair, in either direction (FR-07).
"""

import logging
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from bson import ObjectId
from fastapi import FastAPI
from pymongo import ReturnDocument
from pymongo.asynchronous.database import AsyncDatabase
from pymongo.errors import DuplicateKeyError

from app.users.store import USERS

logger = logging.getLogger(__name__)

CONNECTIONS = "connections"


class ConnectionStatus(StrEnum):
    PENDING = "pending"
    ACCEPTED = "accepted"
    REJECTED = "rejected"


def pair_key(user_a: str | ObjectId, user_b: str | ObjectId) -> str:
    """The two account ids, sorted and joined with ":": ``pair_key(a, b) == pair_key(b, a)``.

    Raises ValueError for an id that is not an ObjectId, or for the same account twice
    (nobody connects with themselves)."""
    ids = []
    for user in (user_a, user_b):
        if not ObjectId.is_valid(user):
            raise ValueError(f"not an account id: {user!r}")
        ids.append(str(ObjectId(user)))  # canonical lowercase hex, whatever was passed
    if ids[0] == ids[1]:
        raise ValueError("a connection needs two different accounts")
    return ":".join(sorted(ids))


# ---------- S2-04: the unique index and sending a request ----------

PAIR_KEY_INDEX = "pair_key_unique"


async def ensure_connection_indexes(db: AsyncDatabase) -> None:
    """The unique index on ``pairKey`` (the duplicate check in both directions relies on it), and
    one index per side for the lists (S2-05): a user's links by status, newest first. Idempotent."""
    await db[CONNECTIONS].create_index("pairKey", unique=True, name=PAIR_KEY_INDEX)
    await db[CONNECTIONS].create_index([("addresseeId", 1), ("status", 1), ("_id", -1)], name="addressee_status")
    await db[CONNECTIONS].create_index([("requesterId", 1), ("status", 1), ("_id", -1)], name="requester_status")


async def ensure_connection_indexes_at_startup(app: FastAPI) -> None:
    """Best effort, in the background like the users indexes: a MongoDB that is not up yet never
    delays startup. On failure, the first request sent creates the index (``send_request``)."""
    try:
        await ensure_connection_indexes(app.state.db)
    except Exception as exc:  # noqa: BLE001 - any failure only means send_request creates it later
        logger.warning("connections index not created at startup, the first request will retry: %s", exc)
        return
    app.state.connection_indexes_ready = True


class AccountNotFound(Exception):
    """The account asked for does not exist."""


class AlreadyLinked(Exception):
    """A request between the two accounts is already pending (in either direction), or they are
    already connected. ``state`` is the link from the requester's point of view, as search
    shows it: ``pending_sent``, ``pending_received`` or ``connected``."""

    def __init__(self, state: str) -> None:
        super().__init__(state)
        self.state = state


def _state_for(link: dict[str, Any], requester: ObjectId) -> str:
    if link.get("status") == ConnectionStatus.ACCEPTED:
        return "connected"
    return "pending_sent" if str(link.get("requesterId")) == str(requester) else "pending_received"


async def send_request(app: FastAPI, requester_id: str, addressee_id: str) -> dict[str, Any]:
    """Ask ``addressee_id`` to connect, on behalf of ``requester_id``. Returns the stored document.

    One link per pair, whoever asked first (``pairKey``, unique index):
    - no link yet: a ``pending`` link is created;
    - a ``rejected`` link: asking again turns it back into ``pending``, from the new requester
      (a rejection reads as "none" in search, so the button is offered again);
    - a ``pending`` link (either direction) or an ``accepted`` one: ``AlreadyLinked``.

    Raises ValueError for the same account twice or an id that is not an ObjectId, and
    ``AccountNotFound`` for an addressee that does not exist."""
    key = pair_key(requester_id, addressee_id)  # ValueError first: no query for a request to oneself
    db: AsyncDatabase = app.state.db
    requester, addressee = ObjectId(requester_id), ObjectId(addressee_id)
    if await db[USERS].find_one({"_id": addressee}, {"_id": 1}) is None:
        raise AccountNotFound(addressee_id)
    if not getattr(app.state, "connection_indexes_ready", False):
        await ensure_connection_indexes(db)
        app.state.connection_indexes_ready = True

    fields = {
        "requesterId": requester,
        "addresseeId": addressee,
        "pairKey": key,
        "status": ConnectionStatus.PENDING.value,
        "createdAt": datetime.now(UTC),
    }
    existing = await db[CONNECTIONS].find_one({"pairKey": key})
    if existing is None:
        try:
            result = await db[CONNECTIONS].insert_one(fields)
        except DuplicateKeyError:
            # The other account (or a double click) created the link between our read and this
            # insert: the unique index decided, answer with what is stored now.
            existing = await db[CONNECTIONS].find_one({"pairKey": key})
            raise AlreadyLinked(_state_for(existing or {}, requester)) from None
        return {"_id": result.inserted_id, **fields}

    if existing.get("status") == ConnectionStatus.REJECTED:
        # Only if it is still rejected: a concurrent request that reopened it first wins.
        reopened = await db[CONNECTIONS].find_one_and_update(
            {"_id": existing["_id"], "status": ConnectionStatus.REJECTED.value},
            {"$set": fields, "$unset": {"respondedAt": ""}},
            return_document=ReturnDocument.AFTER,
        )
        if reopened is not None:
            return reopened
        existing = await db[CONNECTIONS].find_one({"_id": existing["_id"]}) or existing
    raise AlreadyLinked(_state_for(existing, requester))


# ---------- S2-05: answering a request ----------


class LinkNotFound(Exception):
    """No link with this id that the caller is part of (someone else's link reads the same, so its
    existence is not revealed)."""


class NotTheAddressee(Exception):
    """The caller sent this request: only the person asked can answer it."""


class AlreadyAnswered(Exception):
    """The link is no longer pending. ``status`` is what it is now (``accepted`` or ``rejected``)."""

    def __init__(self, status: str) -> None:
        super().__init__(status)
        self.status = status


async def answer_request(db: AsyncDatabase, caller_id: str, link_id: str, accept: bool) -> dict[str, Any]:
    """Accept or reject the pending request ``link_id`` addressed to ``caller_id``. Returns the
    updated document, with ``respondedAt``.

    One atomic update, on the condition that the caller is the addressee and the link is still
    pending: two answers at the same moment (accept and reject, or a double click) cannot both
    apply; the second one gets ``AlreadyAnswered``. Raises ``LinkNotFound`` or ``NotTheAddressee``
    otherwise."""
    caller, link = ObjectId(caller_id), ObjectId(link_id)
    status = ConnectionStatus.ACCEPTED if accept else ConnectionStatus.REJECTED
    updated = await db[CONNECTIONS].find_one_and_update(
        {"_id": link, "addresseeId": caller, "status": ConnectionStatus.PENDING.value},
        {"$set": {"status": status.value, "respondedAt": datetime.now(UTC)}},
        return_document=ReturnDocument.AFTER,
    )
    if updated is not None:
        return updated
    # Why not: read it once to answer precisely.
    current = await db[CONNECTIONS].find_one({"_id": link})
    if current is None or caller not in (current.get("requesterId"), current.get("addresseeId")):
        raise LinkNotFound(link_id)
    if current.get("addresseeId") != caller:
        raise NotTheAddressee(link_id)
    raise AlreadyAnswered(str(current.get("status")))


# ---------- S3-02: who a post goes to ----------


async def accepted_connection_ids(db: AsyncDatabase, user_id: str | ObjectId) -> list[ObjectId]:
    """The accounts with an accepted connection to ``user_id``, in either direction. Pending and
    rejected links are left out. Served by the ``requester_status`` and ``addressee_status`` indexes."""
    me = ObjectId(user_id)
    cursor = db[CONNECTIONS].find(
        {"status": ConnectionStatus.ACCEPTED.value, "$or": [{"requesterId": me}, {"addresseeId": me}]},
        {"requesterId": 1, "addresseeId": 1},
    )
    return [doc["addresseeId"] if doc["requesterId"] == me else doc["requesterId"] async for doc in cursor]
