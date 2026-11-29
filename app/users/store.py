"""The ``users`` collection: indexes and the document written at register."""

from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel
from pymongo.asynchronous.database import AsyncDatabase

USERS = "users"


async def ensure_user_indexes(db: AsyncDatabase) -> None:
    """Unique email (the duplicate check relies on it). Idempotent; called once per process by register."""
    await db[USERS].create_index("email", unique=True, name="email_unique")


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
