"""API for provider offices and the partner systems that act on their behalf."""

import uuid
from datetime import date, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Query, Request, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.common import STANDARD_ERRORS, InputModel, Limit, Offset, error_responses
from app.auth import Principal, require_role, try_principal_from_request
from app.clock import Clock, get_clock
from app.db import SessionLocal, get_session
from app.domain.submission_rules import LineDraft, SubmissionDraft
from app.errors import ValidationFailed
from app.models import LineOutcome, Notification, PriorAuthRequest, RequestStatus, Role
from app.services import submissions, visibility

router = APIRouter(
    prefix="/v1/provider",
    tags=["Provider offices"],
    responses=STANDARD_ERRORS,
)
OfficeUser = Annotated[Principal, Depends(require_role(Role.PROVIDER_OFFICE))]


# --- Schemas ------------------------------------------------------------------------------


class ServiceLineIn(InputModel):
    code: str = Field(description="CPT or HCPCS Level II code.", examples=["27447"], max_length=10)
    units: int = Field(description="Number of units requested.", examples=[1])
    confirm_high_units: bool = Field(
        False,
        description="Set to true to confirm a units value above 30, which is otherwise rejected "
        "as a likely typo.",
    )


class SubmissionIn(InputModel):
    member_number: str = Field(
        description="Member number from the insurance card.", examples=["M100001"], max_length=32
    )
    diagnosis_code: str = Field(description="ICD-10-CM code.", examples=["M17.11"], max_length=10)
    date_of_service: date = Field(
        description="Planned date of service, YYYY-MM-DD. Must be between today (in your "
        "practice's local time zone) and one year from today."
    )
    service_lines: list[ServiceLineIn] = Field(description="One or more procedures (at most 20).")
    clinical_note: str | None = Field(
        None, description="Optional clinical note for the reviewer.", max_length=20_000
    )

    def to_draft(self) -> SubmissionDraft:
        return SubmissionDraft(
            member_number=self.member_number,
            diagnosis_code=self.diagnosis_code,
            date_of_service=self.date_of_service,
            service_lines=[LineDraft(l.code, l.units, l.confirm_high_units) for l in self.service_lines],
            clinical_note=self.clinical_note,
        )


class ServiceLineOut(BaseModel):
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
    def of(cls, r: PriorAuthRequest) -> "RequestOut":
        return cls(
            id=r.id,
            status=r.status,
            member_number=r.member.member_number,
            diagnosis_code=r.diagnosis_code,
            date_of_service=r.date_of_service,
            clinical_note=r.clinical_note,
            submitted_at=r.submitted_at,
            decided_at=r.decided_at,
            service_lines=[
                ServiceLineOut(
                    id=l.id,
                    code=l.code,
                    code_system=l.code_system,
                    units=l.units,
                    outcome=l.outcome,
                    denial_reason=l.denial_reason,
                )
                for l in r.service_lines
            ],
        )


class NotificationOut(BaseModel):
    id: int
    created_at: datetime
    event_type: str
    request_id: uuid.UUID
    status: str


# --- Endpoints ----------------------------------------------------------------------------


@router.post(
    "/prior-auth-requests",
    status_code=status.HTTP_201_CREATED,
    response_model=RequestOut,
    summary="Submit a prior authorization request",
    responses={
        200: {"model": RequestOut, "description": "Replay of an earlier submission with the same Idempotency-Key."},
        **error_responses(409, 422),
    },
)
def submit_request(
    body: SubmissionIn,
    office: OfficeUser,
    response: Response,
    session: Session = Depends(get_session),
    clock: Clock = Depends(get_clock),
    idempotency_key: Annotated[
        str | None,
        Header(
            alias="Idempotency-Key",
            max_length=128,
            description="Recommended for system integrations. Retrying with the same key and "
            "body returns the original request instead of creating a duplicate.",
        ),
    ] = None,
) -> RequestOut:
    """Validation reports every problem at once in `error.details`, each with the `field`
    to fix and a stable `code`. Every attempt, accepted or rejected, is logged with the
    `X-Correlation-ID` returned in the response so support can trace it."""
    request, created = submissions.submit(session, office, body.to_draft(), clock, idempotency_key)
    if not created:
        response.status_code = status.HTTP_200_OK
    return RequestOut.of(request)


def _log_rejected_submission(request: Request, err: ValidationFailed) -> None:
    with SessionLocal() as session:
        office = try_principal_from_request(request, session)
    if office is None or office.role != Role.PROVIDER_OFFICE:
        return  # unauthenticated noise isn't a "submission that didn't go through"
    submissions.record_rejected_attempt(
        office, request.headers.get("idempotency-key"), err.details, 422, get_clock().now()
    )


submit_request.on_validation_error = _log_rejected_submission  # see errors.handle_request_validation_error


@router.get("/prior-auth-requests", response_model=list[RequestOut], summary="List your practice's requests")
def list_requests(
    office: OfficeUser,
    session: Session = Depends(get_session),
    status: RequestStatus | None = None,
    limit: Limit = 50,
    offset: Offset = 0,
) -> list[RequestOut]:
    rows = visibility.list_visible_requests(session, office, status=status, limit=limit, offset=offset)
    return [RequestOut.of(r) for r in rows]


@router.get(
    "/prior-auth-requests/{request_id}",
    response_model=RequestOut,
    summary="Get one of your practice's requests",
    responses=error_responses(404),
)
def get_request(
    request_id: uuid.UUID,
    office: OfficeUser,
    session: Session = Depends(get_session),
    clock: Clock = Depends(get_clock),
) -> RequestOut:
    return RequestOut.of(visibility.get_visible_request(session, office, request_id, clock.now()))


@router.get(
    "/notifications",
    response_model=list[NotificationOut],
    summary="Poll for decision notifications",
)
def list_notifications(
    office: OfficeUser,
    session: Session = Depends(get_session),
    after_id: Annotated[int, Query(ge=0, description="Return notifications with id greater than this.")] = 0,
    limit: Limit = 50,
) -> list[NotificationOut]:
    """Events for your practice in order. Store the last `id` you processed and pass it as
    `after_id` next time."""
    rows = session.scalars(
        select(Notification)
        .where(Notification.practice_id == office.practice_id, Notification.id > after_id)
        .order_by(Notification.id)
        .limit(limit)
    )
    return [
        NotificationOut(
            id=n.id,
            created_at=n.created_at,
            event_type=n.event_type,
            request_id=n.request_id,
            status=n.payload["status"],
        )
        for n in rows
    ]
