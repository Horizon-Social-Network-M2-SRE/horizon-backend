"""The ``users`` collection: indexes and the document written at register."""

import logging
from datetime import UTC, datetime
from typing import Any

from fastapi import FastAPI
from pydantic import BaseModel
from pymongo.asynchronous.database import AsyncDatabase

logger = logging.getLogger(__name__)

USERS = "users"


async def ensure_user_indexes(db: AsyncDatabase) -> None:
    """Unique email (the duplicate check relies on it). Idempotent."""
    await db[USERS].create_index("email", unique=True, name="email_unique")


async def ensure_user_indexes_at_startup(app: FastAPI) -> None:
    """Best effort, run in the background from the lifespan so a MongoDB that is not up yet
    never delays startup. On failure, register creates the index on its first call."""
    try:
        await ensure_user_indexes(app.state.db)
    except Exception as exc:  # noqa: BLE001 - any failure only means register creates it later
        logger.warning("users indexes not created at startup, register will retry: %s", exc)
        return
    app.state.user_indexes_ready = True


def normalize_email(email: str) -> str:
    return email.strip().lower()


def new_user_document(profile: BaseModel, password_hash: str) -> dict[str, Any]:
    """camelCase document, as read by login (``email``, ``passwordHash``) and the users routes."""
    doc = profile.model_dump(by_alias=True, exclude={"password"}, exclude_none=True, mode="json")
    doc["email"] = normalize_email(doc["email"])
    doc["passwordHash"] = password_hash
    doc["searchName"] = f"{doc['firstName']} {doc['lastName']}".lower()
    doc["createdAt"] = datetime.now(UTC)
    return doc
