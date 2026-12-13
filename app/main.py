from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.api import admin, dev, member, provider, reviewer
from app.config import get_settings
from app.db import DbSession
from app.errors import (
    TRANSIENT_DATABASE_ERRORS,
    ApiError,
    handle_api_error,
    handle_request_validation_error,
    handle_transient_database_error,
)
from app.logging_config import configure_logging
from app.middleware import RequestContextMiddleware

DESCRIPTION = """
Prior authorization requests: offices submit them, reviewers decide them, members follow them.

## Authentication
Send `Authorization: Bearer <token>` with the token issued by the identity service.
Each caller has one role, and each role has its own section of the API (`/v1/provider`,
`/v1/member`, `/v1/reviewer`, `/v1/admin`).

## Errors
Every error has the same shape:

```json
{"error": {"code": "validation_failed", "message": "...", "correlation_id": "...",
           "details": [{"field": "service_lines[0].units", "code": "units_require_confirmation",
                        "message": "..."}]}}
```

Branch on `code` (stable); show `message` to people (wording may change). For validation
errors, `details` lists **every** problem in the request, each with the `field` to fix.

## Correlation IDs
Every response carries an `X-Correlation-ID` header. You may send your own (1-64 characters of
`A-Z a-z 0-9 . _ -`) to tie our records to yours. Quote it when contacting support.

## Retries
`503 temporarily_unavailable` means a dependency was briefly down, slow or busy: retry after
the number of seconds in the `Retry-After` header, with backoff. Send an `Idempotency-Key`
header when submitting. Retrying with the same key and body returns
the original request (HTTP 200) instead of creating a duplicate; reusing a key with a
different body returns `409 idempotency_key_reused`.

## Duplicates
A member can have one request per procedure and date of service. Submitting a procedure that
already has a request on that date (open or decided) returns `409 duplicate_request`, with one
entry in `details` per duplicated procedure. To challenge a denial, file an appeal.

## Concurrent changes
Admin views of a request carry its `version`, also sent as an `ETag`. Reassigning a request
requires that value in `If-Match`; if the request changed since you loaded it, you get
`412 stale_version` instead of overwriting someone else's change.

## Request lifecycle
`pending_review` → `in_review` → `approved` | `denied` | `partially_approved`. Decisions are final.
"""

configure_logging()


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(title="Prior Authorization API", version="1.0.0", description=DESCRIPTION)
    app.add_middleware(RequestContextMiddleware, max_body_bytes=settings.max_request_body_bytes)
    app.add_exception_handler(ApiError, handle_api_error)
    app.add_exception_handler(RequestValidationError, handle_request_validation_error)
    for error_type in TRANSIENT_DATABASE_ERRORS:
        app.add_exception_handler(error_type, handle_transient_database_error)

    app.include_router(provider.router)
    app.include_router(member.router)
    app.include_router(reviewer.router)
    app.include_router(admin.router)
    if settings.enable_dev_tokens:
        app.include_router(dev.router)

    @app.get("/healthz", include_in_schema=False)
    def liveness() -> dict:
        """The process is up. Deliberately ignores dependencies: restarting the API can't fix
        a database outage, and failing liveness would only turn an outage into a restart loop."""
        return {"status": "ok"}

    @app.get("/readyz", include_in_schema=False)
    def readiness(session: DbSession):
        """Can serve traffic right now. Load balancers stop routing here while it fails."""
        try:
            with session.begin():
                session.execute(text("SELECT 1"))
        except SQLAlchemyError:
            return JSONResponse({"status": "unavailable", "database": "unreachable"}, status_code=503)
        return {"status": "ready"}

    return app


app = create_app()
