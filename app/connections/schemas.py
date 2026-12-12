"""Request and response bodies of the connections routes (S2-04)."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel

from app.users.schemas import ObjectIdStr, UserSearchResult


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
    responded_at: datetime | None = Field(
        default=None, description="When the addressee accepted or rejected it; null while pending"
    )


def connection_out(doc: dict) -> Connection:
    """The stored document as the API shows it (ids as strings)."""
    return Connection(
        id=str(doc["_id"]),
        requester_id=str(doc["requesterId"]),
        addressee_id=str(doc["addresseeId"]),
        status=doc["status"],
        created_at=doc["createdAt"],
        responded_at=doc.get("respondedAt"),
    )


class ConnectionItem(Connection):
    """A link in a list, with the other person as a search result shows them."""

    user: UserSearchResult = Field(
        description="The other person (never the caller), with `connection` from the caller's view"
    )


class ConnectionsPage(BaseModel):
    """One page of ``GET /connections`` or ``GET /connections/requests``, newest first."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    items: list[ConnectionItem]
    next_cursor: ObjectIdStr | None = Field(
        description="Pass it as `cursor` to get the next page; null when there is none"
    )
