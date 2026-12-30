"""The ``users`` collection: indexes and the document written at register."""

import logging
import unicodedata
from datetime import UTC, datetime
from typing import Any

from fastapi import FastAPI
from pydantic import BaseModel
from pymongo import UpdateOne
from pymongo.asynchronous.database import AsyncDatabase
from pymongo.collation import Collation

logger = logging.getLogger(__name__)

USERS = "users"

# How two majors, specialities or roles compare in the suggestions (#83): they are typed freely, so
# "SRE" and "sre", "Réseaux" and "reseaux" are the same. A query must pass it to use the indexes.
FIELD_COLLATION = Collation("en", strength=1)

# Hyphens and apostrophes count as spaces, on the stored keys and on the search text alike:
# "Ben-Ali" and "ben ali" both become "ben ali", whichever way the user types it.
_SEPARATORS_TO_SPACE = str.maketrans({"-": " ", "'": " ", "’": " "})
# The rule that built an account's search fields. Bump it whenever normalize_name or search_keys
# change: the startup fill then rewrites every account built by an older rule (no migration script).
SEARCH_VERSION = 1
_FILL_BATCH = 500


async def ensure_user_indexes(db: AsyncDatabase) -> None:
    """Unique email (the duplicate check relies on it), unique Google account, the search index on
    ``searchKeys``, and one index per type-specific field for the suggestions. Idempotent."""
    await db[USERS].create_index("email", unique=True, name="email_unique")
    # Only accounts that signed in with Google have googleSub.
    await db[USERS].create_index("googleSub", unique=True, sparse=True, name="google_sub_unique")
    # Multikey: one entry per word start, so an anchored ^prefix query on any word uses the index.
    await db[USERS].create_index("searchKeys", name="search_keys")
    # Suggestions: the accounts with the same major, speciality or role, newest first.
    for field in ("major", "adminRole", "speciality"):
        await db[USERS].create_index([(field, 1), ("_id", -1)], name=f"same_{field}", collation=FIELD_COLLATION)


async def ensure_user_indexes_at_startup(app: FastAPI) -> None:
    """Best effort, run in the background from the lifespan so a MongoDB that is not up yet
    never delays startup. On failure, register creates the index on its first call.
    Then rebuilds the search fields of accounts built by an older rule (``fill_search_keys``)."""
    try:
        await ensure_user_indexes(app.state.db)
    except Exception as exc:  # noqa: BLE001 - any failure only means register creates it later
        logger.warning("users indexes not created at startup, register will retry: %s", exc)
        return
    app.state.user_indexes_ready = True
    try:
        filled = await fill_search_keys(app.state.db)
    except Exception as exc:  # noqa: BLE001 - best effort: retried at the next startup
        logger.warning("search fields not rebuilt at startup, retried at the next start: %s", exc)
        return
    if filled:
        logger.info("search fields rebuilt for %d accounts (rule version %d)", filled, SEARCH_VERSION)


def normalize_name(text: str) -> str:
    """Lowercase, accents removed, hyphens and apostrophes made spaces, spaces collapsed:
    "  Hélène   Ben-Ali " -> "helene ben ali".

    The same rule is applied to the stored fields and to the search text, so both always compare."""
    decomposed = unicodedata.normalize("NFKD", text)
    without_accents = "".join(c for c in decomposed if not unicodedata.combining(c))
    return " ".join(without_accents.casefold().translate(_SEPARATORS_TO_SPACE).split())


def search_keys(first_name: str, last_name: str) -> list[str]:
    """The normalized full name from each word: "Sara Ben-Ali" -> ["sara ben ali", "ben ali", "ali"].
    A search is a ^prefix match on any of them."""
    words = normalize_name(f"{first_name} {last_name}").split()
    return [" ".join(words[i:]) for i in range(len(words))]


def search_fields(first_name: str, last_name: str) -> dict[str, Any]:
    """The fields derived from the name, written at register, on a name edit and by the fill."""
    return {
        # Sort order of the search results, and the keyset cursor: normalized, so "Élodie" sorts
        # before "Zoé" with MongoDB's plain byte-by-byte string comparison.
        "searchName": normalize_name(f"{first_name} {last_name}"),
        "searchKeys": search_keys(first_name, last_name),
        "searchVersion": SEARCH_VERSION,
    }


async def fill_search_keys(db: AsyncDatabase) -> int:
    """(Re)build the search fields of accounts built before ``SEARCH_VERSION``: accounts from
    before S2-03, and every account after a rule change. Idempotent; returns how many were written.

    The name read is part of each update's filter, so an edit made in between is never overwritten
    (the edit writes the current fields itself). An account with a missing name part is indexed on
    the part it has, and logged, rather than stopping the fill at every start."""
    filled = 0
    batch: list[UpdateOne] = []
    outdated = {"searchVersion": {"$ne": SEARCH_VERSION}}
    cursor = db[USERS].find(outdated, {"firstName": 1, "lastName": 1})
    async for doc in cursor:
        first, last = doc.get("firstName"), doc.get("lastName")
        if not first or not last:
            logger.warning("account %s has no firstName or lastName, indexed on what it has", doc["_id"])
        batch.append(
            UpdateOne(
                {"_id": doc["_id"], "firstName": first, "lastName": last, **outdated},
                {"$set": search_fields(first or "", last or "")},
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
