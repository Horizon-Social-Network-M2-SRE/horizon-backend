"""connections module: send a connection request (S2-04), answer it, and list connections and requests (S2-05)."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pymongo.asynchronous.database import AsyncDatabase

from app.auth.deps import REDIS_UNAVAILABLE, CurrentUser
from app.connections.lists import Direction, list_connections, list_requests
from app.connections.metrics import REQUESTS, RESPONSES
from app.connections.schemas import Connection, ConnectionRequest, ConnectionsPage, connection_out
from app.connections.store import (
    AccountNotFound,
    AlreadyAnswered,
    AlreadyLinked,
    LinkNotFound,
    NotTheAddressee,
    answer_request,
    send_request,
)
from app.core.db import get_db
from app.core.responses import validation_error
from app.users.schemas import ErrorResponse, ObjectIdStr

router = APIRouter(
    prefix="/connections",
    tags=["connections"],
    responses={
        status.HTTP_401_UNAUTHORIZED: {"model": ErrorResponse, "description": "Missing or invalid token"},
        **REDIS_UNAVAILABLE,
    },
)

# One message per existing link, from the caller's point of view (same names as search's `connection`).
_ALREADY = {
    "pending_sent": "Connection request already sent",
    "pending_received": "This person already asked to connect with you: answer their request",
    "connected": "Already connected",
}


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_model=Connection,
    responses={
        status.HTTP_404_NOT_FOUND: {"model": ErrorResponse, "description": "No user with this id"},
        status.HTTP_409_CONFLICT: {
            "model": ErrorResponse,
            "description": "A request between the two accounts is already pending (sent by either of them), "
            "or they are already connected",
        },
        status.HTTP_422_UNPROCESSABLE_CONTENT: validation_error("userId missing or not an id, or the caller's own id"),
    },
)
async def send(body: ConnectionRequest, claims: CurrentUser, request: Request) -> Connection:
    """Ask another user to connect. The link starts `pending`; the other user accepts or rejects it.

    One link per pair of users, whoever asked first: a second request in either direction is a
    409. After a rejection, asking again reopens the same link as a new `pending` request."""
    try:
        doc = await send_request(request.app, claims.user_id, body.user_id)
    except ValueError:
        # Same shape as FastAPI's own 422, so the client reads every validation error the same way.
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=[{"type": "value_error", "loc": ["body", "userId"], "msg": "you cannot connect with yourself"}],
        )
    except AccountNotFound:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    except AlreadyLinked as exc:
        REQUESTS.labels("duplicate").inc()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=_ALREADY[exc.state])
    REQUESTS.labels("sent").inc()
    return connection_out(doc)


# ---------- S2-05: answer a request ----------

Db = Annotated[AsyncDatabase, Depends(get_db)]

_ANSWER_ERRORS = {
    status.HTTP_403_FORBIDDEN: {
        "model": ErrorResponse,
        "description": "The caller sent this request: only the person asked can answer",
    },
    status.HTTP_404_NOT_FOUND: {
        "model": ErrorResponse,
        "description": "No connection with this id between the caller and someone else",
    },
    status.HTTP_409_CONFLICT: {"model": ErrorResponse, "description": "The request was already accepted or rejected"},
    status.HTTP_422_UNPROCESSABLE_CONTENT: validation_error("The id is not a connection id"),
}


async def _answer(db: AsyncDatabase, caller_id: str, connection_id: str, accept: bool) -> Connection:
    try:
        doc = await answer_request(db, caller_id, connection_id, accept)
    except LinkNotFound:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Connection not found")
    except NotTheAddressee:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Only the person you asked can answer this request"
        )
    except AlreadyAnswered as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"Request already {exc.status}")
    RESPONSES.labels("accepted" if accept else "rejected").inc()
    return connection_out(doc)


@router.post("/{connection_id}/accept", response_model=Connection, responses=_ANSWER_ERRORS)
async def accept(connection_id: ObjectIdStr, claims: CurrentUser, db: Db) -> Connection:
    """Accept a request addressed to the caller: the two users are connected."""
    return await _answer(db, claims.user_id, connection_id, accept=True)


@router.post("/{connection_id}/reject", response_model=Connection, responses=_ANSWER_ERRORS)
async def reject(connection_id: ObjectIdStr, claims: CurrentUser, db: Db) -> Connection:
    """Reject a request addressed to the caller. The requester is not told; either side may ask again later."""
    return await _answer(db, claims.user_id, connection_id, accept=False)


# ---------- S2-05: lists ----------

Limit = Annotated[int, Query(ge=1, le=50, description="Items per page")]
Cursor = Annotated[ObjectIdStr | None, Query(description="nextCursor of the previous page, for the next one")]
_LIST_ERRORS = {
    status.HTTP_422_UNPROCESSABLE_CONTENT: validation_error("limit outside 1..50, or a cursor that is not an id")
}


@router.get("", response_model=ConnectionsPage, responses=_LIST_ERRORS)
async def connections(claims: CurrentUser, db: Db, limit: Limit = 20, cursor: Cursor = None) -> ConnectionsPage:
    """The caller's connections (accepted, whoever asked), newest first, each with the other person."""
    return await list_connections(db, claims.user_id, limit, cursor)


@router.get("/requests", response_model=ConnectionsPage, responses=_LIST_ERRORS)
async def requests(
    claims: CurrentUser,
    db: Db,
    direction: Annotated[
        Direction, Query(description="received: to answer; sent: waiting for the other person")
    ] = "received",
    limit: Limit = 20,
    cursor: Cursor = None,
) -> ConnectionsPage:
    """The caller's pending requests, newest first. Only the caller's own: received ones to answer,
    or the ones they sent. A rejected request is in neither list."""
    return await list_requests(db, claims.user_id, direction, limit, cursor)
