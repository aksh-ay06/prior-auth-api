"""API for reviewers (nurses and physicians who decide requests)."""

import uuid
from datetime import date, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Response, status
from pydantic import BaseModel, Field

from app.api.common import STANDARD_ERRORS, InputModel, MultiLineText, OutputModel, error_responses
from app.api.dependencies import Paging, Reader, Reviews
from app.auth import Principal, require_role
from app.db import DbSession
from app.models import LineOutcome, PriorAuthRequest, RequestStatus, Role
from app.services.review import LineDecision, queue_query
from app.services.visibility import RequestFilter

router = APIRouter(prefix="/v1/reviewer", tags=["Reviewers"], responses=STANDARD_ERRORS)
ReviewerUser = Annotated[Principal, Depends(require_role(Role.REVIEWER))]


class ReviewerServiceLineOut(OutputModel):
    id: uuid.UUID
    code: str
    code_system: str
    units: int
    outcome: LineOutcome | None
    denial_reason: str | None


class ReviewerRequestOut(BaseModel):
    id: uuid.UUID
    status: RequestStatus
    member_number: str
    member_name: str
    member_date_of_birth: date
    practice_name: str
    diagnosis_code: str
    date_of_service: date
    clinical_note: str | None
    submitted_at: datetime
    assigned_reviewer_user_id: uuid.UUID | None
    assigned_at: datetime | None
    decided_at: datetime | None
    service_lines: list[ReviewerServiceLineOut]

    @classmethod
    def of(cls, pa_request: PriorAuthRequest) -> "ReviewerRequestOut":
        member = pa_request.member
        return cls(
            id=pa_request.id,
            status=pa_request.status,
            member_number=member.member_number,
            member_name=f"{member.first_name} {member.last_name}",
            member_date_of_birth=member.date_of_birth,
            practice_name=pa_request.practice.name,
            diagnosis_code=pa_request.diagnosis_code,
            date_of_service=pa_request.date_of_service,
            clinical_note=pa_request.clinical_note,
            submitted_at=pa_request.submitted_at,
            assigned_reviewer_user_id=pa_request.assigned_reviewer_id,
            assigned_at=pa_request.assigned_at,
            decided_at=pa_request.decided_at,
            service_lines=[ReviewerServiceLineOut.model_validate(line) for line in pa_request.service_lines],
        )


class QueueItemOut(BaseModel):
    """Enough to choose what to pick up; open the request for clinical detail."""

    id: uuid.UUID
    submitted_at: datetime
    date_of_service: date
    practice_name: str
    procedure_codes: list[str]

    @classmethod
    def of(cls, pa_request: PriorAuthRequest) -> "QueueItemOut":
        return cls(
            id=pa_request.id,
            submitted_at=pa_request.submitted_at,
            date_of_service=pa_request.date_of_service,
            practice_name=pa_request.practice.name,
            procedure_codes=[line.code for line in pa_request.service_lines],
        )


class LineDecisionIn(InputModel):
    service_line_id: uuid.UUID
    outcome: LineOutcome
    denial_reason: MultiLineText | None = Field(
        None, max_length=4000, description="Required when outcome is `denied`; not allowed otherwise."
    )

    def to_decision(self) -> LineDecision:
        return LineDecision(self.service_line_id, self.outcome, self.denial_reason)


class DecisionIn(InputModel):
    decisions: list[LineDecisionIn] = Field(description="Exactly one entry per procedure on the request.")


@router.get("/queue", response_model=list[QueueItemOut], summary="Requests waiting to be picked up")
def get_queue(reviewer: ReviewerUser, session: DbSession, page: Paging) -> list[QueueItemOut]:
    """Oldest first. Requests for patients you treat are never shown to you."""
    with session.begin():
        queue = session.scalars(queue_query(reviewer).limit(page.limit).offset(page.offset))
        return [QueueItemOut.of(pa_request) for pa_request in queue]


@router.post(
    "/queue/claim-next",
    response_model=ReviewerRequestOut,
    summary="Pick up the oldest request in the queue",
    responses={204: {"description": "The queue is empty."}},
)
def claim_next(reviewer: ReviewerUser, session: DbSession, reviews: Reviews):
    with session.begin():
        pa_request = reviews.claim_next(reviewer)
        if pa_request is None:
            return Response(status_code=status.HTTP_204_NO_CONTENT)
        return ReviewerRequestOut.of(pa_request)


@router.post(
    "/prior-auth-requests/{request_id}/claim",
    response_model=ReviewerRequestOut,
    summary="Pick up a specific request",
    responses=error_responses(404, 409),
)
def claim(
    request_id: uuid.UUID, reviewer: ReviewerUser, session: DbSession, reviews: Reviews
) -> ReviewerRequestOut:
    """Once claimed, the request is yours until you decide it or an admin reassigns it."""
    with session.begin():
        return ReviewerRequestOut.of(reviews.claim(reviewer, request_id))


@router.get(
    "/prior-auth-requests", response_model=list[ReviewerRequestOut], summary="Requests assigned to me"
)
def my_requests(
    reviewer: ReviewerUser,
    session: DbSession,
    reader: Reader,
    page: Paging,
    status: RequestStatus = RequestStatus.IN_REVIEW,
) -> list[ReviewerRequestOut]:
    """Defaults to your open work (`in_review`). Pass a decided status to see your past decisions."""
    mine = RequestFilter(status=status, assigned_reviewer_id=reviewer.user_id)
    with session.begin():
        return [ReviewerRequestOut.of(pa_request) for pa_request in reader.list(reviewer, mine, page)]


@router.get(
    "/prior-auth-requests/{request_id}",
    response_model=ReviewerRequestOut,
    summary="Get a request",
    responses=error_responses(404),
)
def get_request(
    request_id: uuid.UUID, reviewer: ReviewerUser, session: DbSession, reader: Reader
) -> ReviewerRequestOut:
    """Visible if it's in the queue (and you don't treat the patient), assigned to you, or decided by you."""
    with session.begin():  # commits the audit record of this view
        return ReviewerRequestOut.of(reader.open(reviewer, request_id))


@router.post(
    "/prior-auth-requests/{request_id}/decision",
    response_model=ReviewerRequestOut,
    summary="Decide every procedure on a request",
    responses=error_responses(404, 409, 422),
)
def decide(
    request_id: uuid.UUID, body: DecisionIn, reviewer: ReviewerUser, session: DbSession, reviews: Reviews
) -> ReviewerRequestOut:
    """Approve or deny each procedure; every denial needs a reason. The whole decision is
    recorded at once and is final.

    If the member's coverage no longer includes the date of service, approvals are refused
    with `409 coverage_ended`; denials are still accepted."""
    decisions = [decision.to_decision() for decision in body.decisions]
    with session.begin():  # the decision, its audit event and the office's notification commit together
        return ReviewerRequestOut.of(reviews.decide(reviewer, request_id, decisions))
