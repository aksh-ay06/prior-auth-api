"""Outermost request handling: correlation IDs, request logs, size limits, and a last line of
defence that turns any unexpected exception into the standard error envelope."""

import logging
import re
import time
import uuid

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

from app.errors import InternalError, PayloadTooLarge, error_response
from app.request_context import CORRELATION_HEADER, correlation_id_var

logger = logging.getLogger("app.requests")
_SAFE_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


class RequestContextMiddleware(BaseHTTPMiddleware):
    """Tags every request with a correlation ID, echoed in the response header, in every error
    body, and in every log line. Partners may send their own so both sides can search for the
    same value. Logs carry IDs and the route template only: no bodies, no query values, no PHI."""

    def __init__(self, app, max_body_bytes: int):
        super().__init__(app)
        self._max_body_bytes = max_body_bytes

    async def dispatch(self, request: Request, call_next) -> Response:
        correlation_id = _correlation_id_from(request)
        token = correlation_id_var.set(correlation_id)
        started = time.perf_counter()
        try:
            response = await self._handle(request, call_next)
            _log_request(request, response.status_code, started)
        finally:
            correlation_id_var.reset(token)
        response.headers[CORRELATION_HEADER] = correlation_id
        return response

    async def _handle(self, request: Request, call_next) -> Response:
        if _declared_length(request) > self._max_body_bytes:
            return error_response(
                PayloadTooLarge(f"Request bodies are limited to {self._max_body_bytes} bytes.")
            )
        try:
            return await call_next(request)
        except Exception:
            logger.exception("unhandled error")
            return error_response(
                InternalError("Something went wrong on our side. Quote the correlation ID to support.")
            )


def _correlation_id_from(request: Request) -> str:
    incoming = request.headers.get(CORRELATION_HEADER, "")
    return incoming if _SAFE_ID.match(incoming) else str(uuid.uuid4())


def _declared_length(request: Request) -> int:
    try:
        return int(request.headers.get("content-length", "0"))
    except ValueError:
        return 0


def _log_request(request: Request, status: int, started: float) -> None:
    route = request.scope.get("route")
    logger.info(
        "request",
        extra={
            "method": request.method,
            "route": getattr(route, "path", "unmatched"),  # template, e.g. /v1/.../{request_id}
            "status": status,
            "duration_ms": round((time.perf_counter() - started) * 1000, 1),
        },
    )
