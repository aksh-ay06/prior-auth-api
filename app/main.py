import logging

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError

from app.api import admin, dev, member, provider, reviewer
from app.config import get_settings
from app.errors import ApiError, handle_api_error, handle_request_validation_error
from app.request_context import CorrelationIdMiddleware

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
Send an `Idempotency-Key` header when submitting. Retrying with the same key and body returns
the original request (HTTP 200) instead of creating a duplicate; reusing a key with a
different body returns `409 idempotency_key_reused`.

## Request lifecycle
`pending_review` → `in_review` → `approved` | `denied` | `partially_approved`. Decisions are final.
"""

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")


def create_app() -> FastAPI:
    app = FastAPI(title="Prior Authorization API", version="1.0.0", description=DESCRIPTION)
    app.add_middleware(CorrelationIdMiddleware)
    app.add_exception_handler(ApiError, handle_api_error)
    app.add_exception_handler(RequestValidationError, handle_request_validation_error)

    app.include_router(provider.router)
    app.include_router(member.router)
    app.include_router(reviewer.router)
    app.include_router(admin.router)
    if get_settings().enable_dev_tokens:
        app.include_router(dev.router)

    @app.get("/healthz", include_in_schema=False)
    def healthz() -> dict:
        return {"status": "ok"}

    return app


app = create_app()
