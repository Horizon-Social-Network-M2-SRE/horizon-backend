"""The ``users`` collection: indexes and the document written at register."""

import logging
import unicodedata
from datetime import UTC, datetime
from typing import Any

from fastapi import FastAPI
from pydantic import BaseModel
from pymongo import UpdateOne
from pymongo.asynchronous.database import AsyncDatabase

logger = logging.getLogger(__name__)

USERS = "users"

# A word of a name starts after one of these: "ben-ali" and "o'neil" are found by "ali" and "neil".
_WORD_SEPARATORS = frozenset(" -'’")
_FILL_BATCH = 500


async def ensure_user_indexes(db: AsyncDatabase) -> None:
    """Unique email (the duplicate check relies on it), unique Google account, and the search
    index on ``searchKeys``. Idempotent."""
    await db[USERS].create_index("email", unique=True, name="email_unique")
    # Only accounts that signed in with Google have googleSub.
    await db[USERS].create_index("googleSub", unique=True, sparse=True, name="google_sub_unique")
    # Multikey: one entry per word start, so an anchored ^prefix query on any word uses the index.
    await db[USERS].create_index("searchKeys", name="search_keys")


async def ensure_user_indexes_at_startup(app: FastAPI) -> None:
    """Best effort, run in the background from the lifespan so a MongoDB that is not up yet
    never delays startup. On failure, register creates the index on its first call.
    Then fills ``searchKeys`` for accounts created before the field existed."""
    try:
        await ensure_user_indexes(app.state.db)
    except Exception as exc:  # noqa: BLE001 - any failure only means register creates it later
        logger.warning("users indexes not created at startup, register will retry: %s", exc)
        return
    app.state.user_indexes_ready = True
    try:
        filled = await fill_search_keys(app.state.db)
    except Exception as exc:  # noqa: BLE001 - best effort: retried at the next startup
        logger.warning("searchKeys not filled at startup, retried at the next start: %s", exc)
        return
    if filled:
        logger.info("searchKeys filled for %d existing accounts", filled)


def normalize_name(text: str) -> str:
    """Lowercase, accents removed, spaces collapsed: "  Hélène   DUPONT " -> "helene dupont".

    The same rule is applied to the stored keys and to the search text, so both always compare."""
    decomposed = unicodedata.normalize("NFKD", text)
    without_accents = "".join(c for c in decomposed if not unicodedata.combining(c))
    return " ".join(without_accents.casefold().split())


def search_keys(first_name: str, last_name: str) -> list[str]:
    """The normalized full name from each word start: "Sara Ben-Ali" ->
    ["sara ben-ali", "ben-ali", "ali"]. A search is a ^prefix match on any of them."""
    name = normalize_name(f"{first_name} {last_name}")
    starts = [
        i for i, c in enumerate(name) if c not in _WORD_SEPARATORS and (i == 0 or name[i - 1] in _WORD_SEPARATORS)
    ]
    return list(dict.fromkeys(name[i:] for i in starts))


def search_fields(first_name: str, last_name: str) -> dict[str, Any]:
    """The fields derived from the name, written at register and on a name edit."""
    return {
        "searchName": f"{first_name} {last_name}".lower(),  # sort order of the search results
        "searchKeys": search_keys(first_name, last_name),
    }


async def fill_search_keys(db: AsyncDatabase) -> int:
    """Give ``searchKeys`` to accounts created before it existed. Idempotent; returns how many
    were filled. The name is part of the filter, so an edit made in between is never overwritten."""
    filled = 0
    batch: list[UpdateOne] = []
    cursor = db[USERS].find({"searchKeys": {"$exists": False}}, {"firstName": 1, "lastName": 1})
    async for doc in cursor:
        first, last = doc["firstName"], doc["lastName"]
        batch.append(
            UpdateOne(
                {"_id": doc["_id"], "firstName": first, "lastName": last, "searchKeys": {"$exists": False}},
                {"$set": search_fields(first, last)},
            )
        )
        if len(batch) == _FILL_BATCH:
            filled += (await db[USERS].bulk_write(batch, ordered=False)).modified_count
            batch = []
    if batch:
        filled += (await db[USERS].bulk_write(batch, ordered=False)).modified_count
    return filled


def normalize_email(email: str) -> str:
    return email.strip().lower()


def new_user_document(profile: BaseModel, password_hash: str | None, google_sub: str | None = None) -> dict[str, Any]:
    """camelCase document, as read by login (``email``, ``passwordHash``) and the users routes.

    An account created with Google has ``googleSub`` and no ``passwordHash`` (password sign-in
    then always fails for it, see ``verify_password``)."""
    doc = profile.model_dump(by_alias=True, exclude={"password"}, exclude_none=True, mode="json")
    doc["email"] = normalize_email(doc["email"])
    if password_hash:
        doc["passwordHash"] = password_hash
    if google_sub:
        doc["googleSub"] = google_sub
    doc |= search_fields(doc["firstName"], doc["lastName"])
    doc["createdAt"] = datetime.now(UTC)
    return doc
