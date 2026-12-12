"""connections module: send a connection request (S2-04). Accept, reject and lists come with S2-05."""

from fastapi import APIRouter, HTTPException, Request, status

from app.auth.deps import REDIS_UNAVAILABLE, CurrentUser
from app.connections.metrics import REQUESTS
from app.connections.schemas import Connection, ConnectionRequest, connection_out
from app.connections.store import AccountNotFound, AlreadyLinked, send_request
from app.users.schemas import ErrorResponse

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
        status.HTTP_422_UNPROCESSABLE_CONTENT: {"description": "userId missing or not an id, or the caller's own id"},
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
