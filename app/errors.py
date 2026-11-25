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
        n = len(details)
        problems = "1 problem" if n == 1 else f"{n} problems"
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
    status_code = 409
    code = "conflict"

    def __init__(self, message: str, code: str | None = None):
        super().__init__(message)
        if code:
            self.code = code


def error_body(code: str, message: str, details: list[FieldError] | None = None) -> dict:
    return {
        "error": {
            "code": code,
            "message": message,
            "correlation_id": correlation_id_var.get(),
            "details": [asdict(d) for d in details or []],
        }
    }


async def handle_api_error(_: Request, exc: ApiError) -> JSONResponse:
    return JSONResponse(error_body(exc.code, exc.message, exc.details), status_code=exc.status_code)


def field_errors_from_pydantic(exc: RequestValidationError) -> list[FieldError]:
    return [_translate_pydantic_error(e) for e in exc.errors()]


async def handle_request_validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    err = ValidationFailed(field_errors_from_pydantic(exc))
    # Body validation fails before the endpoint runs, so an endpoint that must observe its
    # own rejections (the submission endpoint logs every attempt) registers a hook instead.
    endpoint = getattr(request.scope.get("route"), "endpoint", None)
    hook = getattr(endpoint, "on_validation_error", None)
    if hook is not None:
        hook(request, err)
    return await handle_api_error(request, err)


# Pydantic's default messages are written for Python developers. Offices need plain
# instructions, so the common cases are reworded; anything else falls back to Pydantic's text.
_PYDANTIC_MESSAGES = {
    "missing": "This field is required.",
    "extra_forbidden": "This field is not recognized. Remove it.",
    "date_from_datetime_parsing": "Use a calendar date in YYYY-MM-DD format, e.g. 2026-03-15.",
    "date_parsing": "Use a calendar date in YYYY-MM-DD format, e.g. 2026-03-15.",
    "date_type": "Use a calendar date in YYYY-MM-DD format, e.g. 2026-03-15.",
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


def _translate_pydantic_error(e: dict) -> FieldError:
    # Pydantic locations look like ("body", "service_lines", 0, "units").
    loc = list(e.get("loc", ()))
    if loc and loc[0] in ("body", "query", "path", "header"):
        loc = loc[1:]
    field = ""
    for part in loc:
        if isinstance(part, int):
            field += f"[{part}]"
        else:
            field += f".{part}" if field else str(part)
    err_type = e.get("type", "invalid")
    if err_type == "value_error":
        # Raised by our own validators: the ValueError carries a "code: message" pair.
        raw = str(e.get("ctx", {}).get("error", e.get("msg", "")))
        code, _, message = raw.partition(": ")
        return FieldError(field or "body", code, message or raw)
    message = _PYDANTIC_MESSAGES.get(err_type, e.get("msg", "Invalid value."))
    return FieldError(field or "body", err_type, message)
