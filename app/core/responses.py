"""OpenAPI response entries shared by the routers."""

from typing import Any

# FastAPI's own 422 body ({"detail": [{"loc", "msg", "type"}, ...]}), which it puts in the contract for
# every route that validates input. The 422s the routes raise themselves use the same shape.
_VALIDATION_ERROR_SCHEMA = {"$ref": "#/components/schemas/HTTPValidationError"}


def validation_error(description: str) -> dict[str, Any]:
    """A 422 with our own description that keeps its body typed.

    ``responses={422: {"description": ...}}`` alone replaces FastAPI's entry and drops the schema, so the
    generated web client would read the error as untyped data (horizon-web #50)."""
    return {"description": description, "content": {"application/json": {"schema": _VALIDATION_ERROR_SCHEMA}}}
