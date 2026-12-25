"""The events ``/ws`` sends, and their place in the API contract (S3-09).

OpenAPI has no WebSocket operations, so FastAPI leaves ``/ws`` out of the schema. ``document_live_feed``
adds the events to ``components.schemas``, where horizon-web's client generator finds them, and
describes the socket itself under ``x-websocket``. The protocol is explained in ``app/feed/live.py``.
"""

from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import FastAPI
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, TypeAdapter
from pydantic.alias_generators import to_camel

from app.users.schemas import ObjectIdStr

PROTOCOL = "horizon.v1"
BEARER_PREFIX = "bearer."
CLOSE_UNAUTHORIZED = 4401  # no valid token, or it expired while the socket was open
CLOSE_UNAVAILABLE = 1013  # "try again later": this replica cannot reach Redis
CLOSE_GOING_AWAY = 1001  # the api is shutting down


def _in_utc(value: datetime) -> datetime:
    """MongoDB returns naive datetimes, in UTC."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


class FeedPostEvent(BaseModel):
    """A new post in the reader's feed. Read it with `GET /feed?since=<cursor>`. The same event can
    arrive twice: deduplicate by `postId`."""

    model_config = ConfigDict(
        alias_generator=to_camel, populate_by_name=True, json_schema_serialization_defaults_required=True
    )

    type: Literal["feed.post"] = "feed.post"
    post_id: ObjectIdStr
    author_id: ObjectIdStr
    created_at: Annotated[datetime, AfterValidator(_in_utc)]


class ResyncEvent(BaseModel):
    """Events may have been missed: catch up with `GET /feed?since=<cursor>`."""

    model_config = ConfigDict(json_schema_serialization_defaults_required=True)

    type: Literal["resync"] = "resync"


LiveEvent = Annotated[FeedPostEvent | ResyncEvent, Field(discriminator="type")]
LIVE_EVENT: TypeAdapter[FeedPostEvent | ResyncEvent] = TypeAdapter(LiveEvent)

SCHEMA_REF = "#/components/schemas/{model}"

WEBSOCKET = {
    "/ws": {
        "summary": "Live feed: one JSON text message per event, nothing is expected from the client",
        "subprotocol": PROTOCOL,
        "authentication": f"The access token, as the subprotocol `{BEARER_PREFIX}<token>` next to `{PROTOCOL}` "
        "(browsers) or as `Authorization: Bearer <token>`. Never in the URL.",
        "message": {"$ref": SCHEMA_REF.format(model="LiveEvent")},
        "closeCodes": {
            str(CLOSE_UNAUTHORIZED): "Token missing, invalid or expired: refresh it, reconnect, catch up",
            str(CLOSE_UNAVAILABLE): "This replica cannot reach Redis: retry later",
            str(CLOSE_GOING_AWAY): "The api is shutting down: reconnect",
        },
    }
}


def document_live_feed(app: FastAPI) -> None:
    """Adds the events and ``/ws`` to the schema of ``app`` (``/openapi.json`` and the exported file)."""
    build = app.openapi

    def openapi() -> dict[str, Any]:
        if app.openapi_schema is None:
            schema = build()
            # "serialization": the api always sends ``type``, so it is required.
            union = LIVE_EVENT.json_schema(ref_template=SCHEMA_REF, mode="serialization")
            schemas = schema["components"]["schemas"]
            schemas.update(union.pop("$defs"))
            schemas["LiveEvent"] = {**union, "title": "LiveEvent", "description": "Every message `/ws` sends."}
            schema["x-websocket"] = WEBSOCKET
            app.openapi_schema = schema
        return app.openapi_schema

    app.openapi = openapi  # type: ignore[method-assign]
