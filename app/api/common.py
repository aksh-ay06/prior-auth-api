"""Small pieces shared by the audience-specific routers."""

from typing import Annotated

from fastapi import Query
from pydantic import BaseModel, ConfigDict

from app.errors import error_body

Limit = Annotated[int, Query(ge=1, le=100, description="Page size (max 100).")]
Offset = Annotated[int, Query(ge=0, description="Number of results to skip.")]


class InputModel(BaseModel):
    """Base for request bodies. Unknown fields are rejected so a misspelt field
    (`unit` for `units`) is reported instead of silently ignored."""

    model_config = ConfigDict(extra="forbid")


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
        s: {"description": descriptions[s], "content": {"application/json": {"example": example}}}
        for s in statuses
    }


STANDARD_ERRORS = error_responses(401, 403)
