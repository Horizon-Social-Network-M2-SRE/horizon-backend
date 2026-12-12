"""Request and response bodies of the connections routes (S2-04)."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel

from app.users.schemas import ObjectIdStr


class ConnectionRequest(BaseModel):
    """Ask someone to connect."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="forbid")

    user_id: ObjectIdStr = Field(description="The account to connect with (not the caller's own)")


class Connection(BaseModel):
    """A link between two accounts. ``requesterId`` asked, ``addresseeId`` answers (S2-05)."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    id: ObjectIdStr
    requester_id: ObjectIdStr
    addressee_id: ObjectIdStr
    status: Literal["pending", "accepted", "rejected"]
    created_at: datetime


def connection_out(doc: dict) -> Connection:
    """The stored document as the API shows it (ids as strings)."""
    return Connection(
        id=str(doc["_id"]),
        requester_id=str(doc["requesterId"]),
        addressee_id=str(doc["addresseeId"]),
        status=doc["status"],
        created_at=doc["createdAt"],
    )
