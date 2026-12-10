"""The ``connections`` collection: names shared by search (S2-03) and the connections routes
(S2-04, S2-05), so both read and write the same documents.

A document links two accounts: ``requesterId``, ``addresseeId``, ``pairKey``, ``status`` and
``createdAt`` (project plan, data model). ``pairKey`` is the same whichever account asked first,
so a unique index on it allows one link per pair, in either direction (FR-07).
"""

from enum import StrEnum

from bson import ObjectId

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
