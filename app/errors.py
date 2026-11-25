"""One error shape for the whole API, so partner integrations can handle failures generically:

    {
      "error": {
        "code": "validation_failed",
        "message": "The request has 2 problems. Fix each one listed in `details` and resubmit.",
        "correlation_id": "6f1c...",
        "details": [
          {"field": "service_lines[0].units", "code": "units_too_high", "message": "..."}
        ]
      }
    }

`code` values are stable and documented; `message` text may be reworded at any time.
Each error code is its own class, so the full catalogue of codes is listed in this file.
"""

from dataclasses import asdict, dataclass

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from app.request_context import correlation_id_var


@dataclass(frozen=True)
class FieldError:
    field: str  # JSON path into the request body, e.g. "service_lines[1].code"
    code: str
    message: str


class ApiError(Exception):
    status_code = 400
    code = "bad_request"

    def __init__(self, message: str, details: list[FieldError] | None = None):
        super().__init__(message)
        self.message = message
        self.details = details or []


class ValidationFailed(ApiError):
    status_code = 422
    code = "validation_failed"

    def __init__(self, details: list[FieldError]):
        problems = "1 problem" if len(details) == 1 else f"{len(details)} problems"
        super().__init__(
            f"The request has {problems}. Fix each one listed in `details` and resubmit.",
            details,
        )


class Unauthenticated(ApiError):
    status_code = 401
    code = "unauthenticated"


class Forbidden(ApiError):
    status_code = 403
    code = "forbidden"


class NotFound(ApiError):
    status_code = 404
    code = "not_found"


class Conflict(ApiError):
    """The request is well-formed but clashes with the current state of the resource."""

    status_code = 409
    code = "conflict"


class AlreadyDecided(Conflict):
    code = "already_decided"


class NotClaimable(Conflict):
    code = "not_claimable"


class NotAssignedToYou(Conflict):
    code = "not_assigned_to_you"


class ReviewerConflictOfInterest(Conflict):
    code = "reviewer_conflict_of_interest"


class IdempotencyKeyReused(Conflict):
    code = "idempotency_key_reused"


def error_body(code: str, message: str, details: list[FieldError] | None = None) -> dict:
    return {
        "error": {
            "code": code,
            "message": message,
            "correlation_id": correlation_id_var.get(),
            "details": [asdict(detail) for detail in details or []],
        }
    }


async def handle_api_error(_: Request, exc: ApiError) -> JSONResponse:
    return JSONResponse(error_body(exc.code, exc.message, exc.details), status_code=exc.status_code)


async def handle_request_validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    return await handle_api_error(request, validation_failed_from_pydantic(exc))


def validation_failed_from_pydantic(exc: RequestValidationError) -> ValidationFailed:
    return ValidationFailed([_translate_pydantic_error(error) for error in exc.errors()])


# Pydantic's default messages are written for Python developers. Offices need plain
# instructions, so the common cases are reworded; anything else falls back to Pydantic's text.
_DATE_HINT = "Use a calendar date in YYYY-MM-DD format, e.g. 2026-03-15."
_PYDANTIC_MESSAGES = {
    "missing": "This field is required.",
    "extra_forbidden": "This field is not recognized. Remove it.",
    "date_from_datetime_parsing": _DATE_HINT,
    "date_parsing": _DATE_HINT,
    "date_type": _DATE_HINT,
    "int_parsing": "Must be a whole number.",
    "int_type": "Must be a whole number.",
    "int_from_float": "Must be a whole number.",
    "string_type": "Must be a string.",
    "uuid_parsing": "Must be a UUID.",
    "json_invalid": "The request body is not valid JSON.",
    "model_attributes_type": "Must be a JSON object.",
    "dict_type": "Must be a JSON object.",
    "list_type": "Must be a JSON array.",
}


def _translate_pydantic_error(error: dict) -> FieldError:
    error_type = error.get("type", "invalid")
    message = _PYDANTIC_MESSAGES.get(error_type, error.get("msg", "Invalid value."))
    return FieldError(_field_path(error.get("loc", ())), error_type, message)


def _field_path(location: tuple) -> str:
    """("body", "service_lines", 0, "units") -> "service_lines[0].units"."""
    parts = list(location)
    if parts and parts[0] in ("body", "query", "path", "header"):
        parts = parts[1:]
    path = ""
    for part in parts:
        if isinstance(part, int):
            path += f"[{part}]"
        else:
            path += f".{part}" if path else str(part)
    return path or "body"
