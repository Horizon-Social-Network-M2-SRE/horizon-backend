"""Every 422 in the contract is typed (#61, horizon-web #50): the web client reads it as
HTTPValidationError, including on the routes that describe their own 422."""

TYPED = {"$ref": "#/components/schemas/HTTPValidationError"}


def _unprocessable(app):
    for path, operations in app.openapi()["paths"].items():
        for method, operation in operations.items():
            response = operation.get("responses", {}).get("422")
            if response is not None:
                yield f"{method.upper()} {path}", response


def _schema(response):
    return response.get("content", {}).get("application/json", {}).get("schema")


def test_every_422_has_the_validation_error_body(app):
    assert [route for route, response in _unprocessable(app) if _schema(response) != TYPED] == []


def test_the_routes_that_describe_their_422_keep_the_description(app):
    described = dict(_unprocessable(app))
    assert described["POST /posts"]["description"] == "text missing, empty once trimmed, or over 1000 characters"
    assert described["PATCH /users/me"]["description"].startswith("Invalid field")


def test_the_validation_error_schema_is_in_the_contract(app):
    assert {"HTTPValidationError", "ValidationError"} <= set(app.openapi()["components"]["schemas"])
