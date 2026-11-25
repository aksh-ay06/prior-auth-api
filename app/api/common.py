"""Small pieces shared by the audience-specific routers."""

from pydantic import BaseModel, ConfigDict

from app.errors import error_body


class InputModel(BaseModel):
    """Base for request bodies. Unknown fields are rejected so a misspelt field
    (`unit` for `units`) is reported instead of silently ignored."""

    model_config = ConfigDict(extra="forbid")


class OutputModel(BaseModel):
    """Base for responses that mirror an ORM object field-for-field."""

    model_config = ConfigDict(from_attributes=True)


def error_responses(*statuses: int) -> dict:
    """OpenAPI documentation for the standard error envelope."""
    descriptions = {
        401: "Missing or invalid bearer token.",
        403: "The caller's role can't use this endpoint.",
        404: "Not found, or not visible to this caller.",
        409: "The request conflicts with the current state (see `error.code`).",
        422: "Validation failed. `error.details` lists every problem, each with a `field` path.",
    }
    example = error_body("validation_failed", "The request has 1 problem. ...")
    return {
        status: {"description": descriptions[status], "content": {"application/json": {"example": example}}}
        for status in statuses
    }


STANDARD_ERRORS = error_responses(401, 403)
