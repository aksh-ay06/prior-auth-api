"""Small pieces shared by the audience-specific routers."""

import unicodedata
from typing import Annotated

from pydantic import AfterValidator, BaseModel, ConfigDict
from pydantic_core import PydanticCustomError

from app.errors import error_body

CONTROL_CHARACTER = "control_character"
_LINE_BREAKS = frozenset("\t\n\r")


def _text_without_control_characters(allowed: frozenset[str]):
    def check(value: str) -> str:
        for character in value:
            # Cc: control characters, e.g. NUL, which PostgreSQL can't store in text at all.
            # Cs: lone surrogates, which JSON allows ("\ud800") but can't be encoded as UTF-8.
            if unicodedata.category(character) in ("Cc", "Cs") and character not in allowed:
                raise PydanticCustomError(
                    CONTROL_CHARACTER,
                    "Contains a control or invalid character (U+{code:04X}). Remove it and resubmit.",
                    {"code": ord(character)},
                )
        return value

    return AfterValidator(check)


# Every free-form string the API accepts uses one of these two types, so bad characters are
# a 422 naming the field, never a database error (and a 500) further down.
SingleLineText = Annotated[str, _text_without_control_characters(frozenset())]
MultiLineText = Annotated[str, _text_without_control_characters(_LINE_BREAKS)]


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
