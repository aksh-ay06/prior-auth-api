"""API for provider offices and the partner systems that act on their behalf."""

import logging
import uuid
from collections.abc import Callable, Coroutine
from datetime import date, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Query, Request, Response, status
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.api.common import (
    STANDARD_ERRORS,
    InputModel,
    MultiLineText,
    OutputModel,
    SingleLineText,
    error_responses,
)
from app.api.dependencies import Attempts, Outbox, Paging, Reader, Submissions
from app.auth import Principal, require_role, try_principal_from_request
from app.clock import get_clock
from app.db import DbSession, RequestSession
from app.domain.submission_rules import LineDraft, SubmissionDraft
from app.errors import ApiError, validation_failed_from_pydantic
from app.models import LineOutcome, Notification, PriorAuthRequest, RequestStatus, Role
from app.services.attempts import AttemptLog, SubmissionContext
from app.services.notifications import NotificationCursor, NotificationPage
from app.services.visibility import RequestFilter

logger = logging.getLogger(__name__)
OfficeUser = Annotated[Principal, Depends(require_role(Role.PROVIDER_OFFICE))]
IDEMPOTENCY_HEADER = "Idempotency-Key"


# --- Schemas ------------------------------------------------------------------------------


class ServiceLineIn(InputModel):
    code: SingleLineText = Field(description="CPT or HCPCS Level II code.", examples=["27447"], max_length=10)
    units: int = Field(description="Number of units requested.", examples=[1])
    confirm_high_units: bool = Field(
        False,
        description="Set to true to confirm a units value above 30, which is otherwise rejected "
        "as a likely typo.",
    )


class SubmissionIn(InputModel):
    member_number: SingleLineText = Field(
        description="Member number from the insurance card.", examples=["M100001"], max_length=32
    )
    diagnosis_code: SingleLineText = Field(description="ICD-10-CM code.", examples=["M17.11"], max_length=10)
    date_of_service: date = Field(
        description="Planned date of service, YYYY-MM-DD. Must be between today (in your "
        "practice's local time zone) and one year from today."
    )
    service_lines: list[ServiceLineIn] = Field(description="One or more procedures (at most 20).")
    clinical_note: MultiLineText | None = Field(
        None, description="Optional clinical note for the reviewer.", max_length=20_000
    )

    def to_draft(self) -> SubmissionDraft:
        return SubmissionDraft(
            member_number=self.member_number,
            diagnosis_code=self.diagnosis_code,
            date_of_service=self.date_of_service,
            service_lines=[
                LineDraft(line.code, line.units, line.confirm_high_units) for line in self.service_lines
            ],
            clinical_note=self.clinical_note,
        )


class ServiceLineOut(OutputModel):
    id: uuid.UUID
    code: str
    code_system: str
    units: int
    outcome: LineOutcome | None = Field(description="null until the request is decided.")
    denial_reason: str | None


class RequestOut(BaseModel):
    id: uuid.UUID
    status: RequestStatus
    member_number: str
    diagnosis_code: str
    date_of_service: date
    clinical_note: str | None
    submitted_at: datetime
    decided_at: datetime | None
    service_lines: list[ServiceLineOut]

    @classmethod
    def of(cls, pa_request: PriorAuthRequest) -> "RequestOut":
        return cls(
            id=pa_request.id,
            status=pa_request.status,
            member_number=pa_request.member.member_number,
            diagnosis_code=pa_request.diagnosis_code,
            date_of_service=pa_request.date_of_service,
            clinical_note=pa_request.clinical_note,
            submitted_at=pa_request.submitted_at,
            decided_at=pa_request.decided_at,
            service_lines=[ServiceLineOut.model_validate(line) for line in pa_request.service_lines],
        )


class NotificationOut(BaseModel):
    id: int
    created_at: datetime
    event_type: str
    request_id: uuid.UUID
    status: str

    @classmethod
    def of(cls, notification: Notification) -> "NotificationOut":
        return cls(
            id=notification.id,
            created_at=notification.created_at,
            event_type=notification.event_type,
            request_id=notification.request_id,
            status=notification.payload["status"],
        )


class NotificationPageOut(BaseModel):
    notifications: list[NotificationOut]
    next_cursor: str = Field(
        description="Pass as `cursor` on your next poll. Store it only after you've processed "
        "the notifications in this page, so a crash replays them rather than losing them."
    )

    @classmethod
    def of(cls, page: NotificationPage) -> "NotificationPageOut":
        return cls(
            notifications=[NotificationOut.of(notification) for notification in page.notifications],
            next_cursor=page.next_cursor.encode(),
        )


# --- Submission endpoint ------------------------------------------------------------------


class LogsSchemaRejections(APIRoute):
    """Route class for the submission endpoint. A body that fails schema validation is
    rejected before the endpoint runs, so this route records those rejections in the
    submission-attempt log too: support must see every attempt, however malformed."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handle = super().get_route_handler()

        async def handle_and_log_schema_rejections(http_request: Request) -> Response:
            try:
                return await handle(http_request)
            except RequestValidationError as exc:
                await run_in_threadpool(_log_schema_rejection, http_request, exc)
                raise

        return handle_and_log_schema_rejections


def _log_schema_rejection(http_request: Request, exc: RequestValidationError) -> None:
    # Runs outside dependency injection (the endpoint never ran), so it has its own session.
    with RequestSession() as session:
        try:
            with session.begin():
                office = try_principal_from_request(http_request, session)
        except SQLAlchemyError:
            logger.exception("could not identify caller of a rejected submission")
            return  # best effort: never let bookkeeping replace the 422 the office should get
        if office is None or office.role != Role.PROVIDER_OFFICE:
            return  # unauthenticated noise isn't a "submission that didn't go through"
        context = SubmissionContext(office, http_request.headers.get(IDEMPOTENCY_HEADER))
        attempts = AttemptLog(session, get_clock())
        _record_rejected_attempt(session, attempts, context, validation_failed_from_pydantic(exc))


def _record_rejected_attempt(
    session: Session, attempts: AttemptLog, context: SubmissionContext, rejection: ApiError
) -> None:
    """Commit the rejection to the support log in a transaction of its own: the submission's
    transaction has already been rolled back.

    Best effort: if this write fails (e.g. the database is struggling), the office must still
    get the real rejection, not a 500 caused by our bookkeeping. The failure is logged with
    the correlation ID so the gap in the support log is itself traceable."""
    try:
        with session.begin():
            attempts.stage_rejected(context, rejection.status_code, rejection.details)
    except SQLAlchemyError:
        logger.exception("could not record rejected submission attempt")


submission_router = APIRouter(route_class=LogsSchemaRejections)


@submission_router.post(
    "/prior-auth-requests",
    status_code=status.HTTP_201_CREATED,
    response_model=RequestOut,
    summary="Submit a prior authorization request",
    responses={
        200: {
            "model": RequestOut,
            "description": "Replay of an earlier submission with the same Idempotency-Key.",
        },
        **error_responses(409, 422),
    },
)
def submit_request(
    body: SubmissionIn,
    office: OfficeUser,
    session: DbSession,
    submissions: Submissions,
    attempts: Attempts,
    response: Response,
    idempotency_key: Annotated[
        SingleLineText | None,
        Header(
            alias=IDEMPOTENCY_HEADER,
            max_length=128,
            description="Recommended for system integrations. Retrying with the same key and "
            "body returns the original request instead of creating a duplicate.",
        ),
    ] = None,
) -> RequestOut:
    """Validation reports every problem at once in `error.details`, each with the `field`
    to fix and a stable `code`. Every attempt, accepted or rejected, is logged with the
    `X-Correlation-ID` returned in the response so support can trace it.

    A request for a procedure the member already has a request for on the same date of
    service (open or decided) is rejected with `409 duplicate_request`."""
    context = SubmissionContext(office, idempotency_key)
    try:
        with session.begin():
            result = submissions.submit(context, body.to_draft())
            out = RequestOut.of(result.pa_request)
    except ApiError as rejection:
        _record_rejected_attempt(session, attempts, context, rejection)
        raise
    if not result.created:
        response.status_code = status.HTTP_200_OK
    return out


# --- Reading ------------------------------------------------------------------------------

router = APIRouter(prefix="/v1/provider", tags=["Provider offices"], responses=STANDARD_ERRORS)
router.include_router(submission_router)


@router.get("/prior-auth-requests", response_model=list[RequestOut], summary="List your practice's requests")
def list_requests(
    office: OfficeUser, session: DbSession, reader: Reader, page: Paging, status: RequestStatus | None = None
) -> list[RequestOut]:
    with session.begin():
        requests = reader.list(office, RequestFilter(status=status), page)
        return [RequestOut.of(pa_request) for pa_request in requests]


@router.get(
    "/prior-auth-requests/{request_id}",
    response_model=RequestOut,
    summary="Get one of your practice's requests",
    responses=error_responses(404),
)
def get_request(request_id: uuid.UUID, office: OfficeUser, session: DbSession, reader: Reader) -> RequestOut:
    with session.begin():  # commits the audit record of this view
        return RequestOut.of(reader.open(office, request_id))


@router.get("/notifications", response_model=NotificationPageOut, summary="Poll for decision notifications")
def list_notifications(
    office: OfficeUser,
    session: DbSession,
    outbox: Outbox,
    cursor: Annotated[str | None, Query(description="`next_cursor` from your previous poll.")] = None,
    limit: Annotated[int, Query(ge=1, le=100, description="Maximum notifications to return.")] = 50,
) -> NotificationPageOut:
    """Your practice's events in commit order, delivered at least once: process them, then
    store `next_cursor`. An empty page returns the same cursor, so you can poll in a loop."""
    position = NotificationCursor.decode(cursor)
    with session.begin():
        return NotificationPageOut.of(outbox.after(office.require_practice_id(), position, limit))
