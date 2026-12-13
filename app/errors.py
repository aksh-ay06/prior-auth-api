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

import logging
from dataclasses import asdict, dataclass

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import InterfaceError, OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from app.request_context import correlation_id_var

logger = logging.getLogger(__name__)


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


class DuplicateRequest(Conflict):
    """The member already has a request for the same procedure and date of service."""

    code = "duplicate_request"


class PreconditionRequired(ApiError):
    status_code = 428
    code = "precondition_required"


class StaleVersion(ApiError):
    """The caller acted on an out-of-date view of the resource (If-Match didn't match)."""

    status_code = 412
    code = "stale_version"


class CoverageEnded(Conflict):
    """The member's coverage no longer includes the date of service."""

    code = "coverage_ended"


class PayloadTooLarge(ApiError):
    status_code = 413
    code = "payload_too_large"


class InternalError(ApiError):
    status_code = 500
    code = "internal_error"


class TemporarilyUnavailable(ApiError):
    """A dependency is down, slow or contended. Safe to retry after `Retry-After` seconds;
    use an Idempotency-Key on submissions so a retry can never create a duplicate."""

    status_code = 503
    code = "temporarily_unavailable"
    retry_after_seconds = 2


# Database failures that are transient by nature: connection lost or refused, pool exhausted,
# and (all OperationalError subclasses in psycopg) lock/statement timeouts, serialization
# failures, deadlocks and server shutdown. Other database errors are bugs and stay 500s.
TRANSIENT_DATABASE_ERRORS = (OperationalError, InterfaceError, PoolTimeoutError)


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
    return error_response(exc)


def error_response(exc: ApiError) -> JSONResponse:
    headers = {}
    if isinstance(exc, TemporarilyUnavailable):
        headers["Retry-After"] = str(exc.retry_after_seconds)
    return JSONResponse(error_body(exc.code, exc.message, exc.details), exc.status_code, headers=headers)


async def handle_transient_database_error(_: Request, exc: Exception) -> JSONResponse:
    logger.warning("transient database failure: %s", type(exc).__name__)
    return error_response(
        TemporarilyUnavailable("The service is temporarily unable to complete this request. Retry shortly.")
    )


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
