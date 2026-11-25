"""API for reviewers (nurses and physicians who decide requests)."""

import uuid
from datetime import date, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Response, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.common import STANDARD_ERRORS, InputModel, Limit, Offset, error_responses
from app.auth import Principal, require_role
from app.clock import Clock, get_clock
from app.db import get_session
from app.models import LineOutcome, PriorAuthRequest, RequestStatus, Role
from app.services import review, visibility
from app.services.review import LineDecision

router = APIRouter(prefix="/v1/reviewer", tags=["Reviewers"], responses=STANDARD_ERRORS)
ReviewerUser = Annotated[Principal, Depends(require_role(Role.REVIEWER))]


class ReviewerServiceLineOut(BaseModel):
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
    def of(cls, r: PriorAuthRequest) -> "ReviewerRequestOut":
        return cls(
            id=r.id,
            status=r.status,
            member_number=r.member.member_number,
            member_name=f"{r.member.first_name} {r.member.last_name}",
            member_date_of_birth=r.member.date_of_birth,
            practice_name=r.practice.name,
            diagnosis_code=r.diagnosis_code,
            date_of_service=r.date_of_service,
            clinical_note=r.clinical_note,
            submitted_at=r.submitted_at,
            assigned_reviewer_user_id=r.assigned_reviewer_id,
            assigned_at=r.assigned_at,
            decided_at=r.decided_at,
            service_lines=[
                ReviewerServiceLineOut(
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


class QueueItemOut(BaseModel):
    """Enough to choose what to pick up; open the request for clinical detail."""

    id: uuid.UUID
    submitted_at: datetime
    date_of_service: date
    practice_name: str
    procedure_codes: list[str]


class LineDecisionIn(InputModel):
    service_line_id: uuid.UUID
    outcome: LineOutcome
    denial_reason: str | None = Field(
        None, max_length=4000, description="Required when outcome is `denied`; not allowed otherwise."
    )


class DecisionIn(InputModel):
    decisions: list[LineDecisionIn] = Field(description="Exactly one entry per procedure on the request.")


@router.get("/queue", response_model=list[QueueItemOut], summary="Requests waiting to be picked up")
def get_queue(
    reviewer: ReviewerUser,
    session: Session = Depends(get_session),
    limit: Limit = 50,
    offset: Offset = 0,
) -> list[QueueItemOut]:
    """Oldest first. Requests for patients you treat are never shown to you."""
    rows = session.scalars(review.queue_query(reviewer).limit(limit).offset(offset))
    return [
        QueueItemOut(
            id=r.id,
            submitted_at=r.submitted_at,
            date_of_service=r.date_of_service,
            practice_name=r.practice.name,
            procedure_codes=[l.code for l in r.service_lines],
        )
        for r in rows
    ]


@router.post(
    "/queue/claim-next",
    response_model=ReviewerRequestOut,
    summary="Pick up the oldest request in the queue",
    responses={204: {"description": "The queue is empty."}},
)
def claim_next(
    reviewer: ReviewerUser,
    session: Session = Depends(get_session),
    clock: Clock = Depends(get_clock),
):
    request = review.claim_next(session, reviewer, clock)
    if request is None:
        return Response(status_code=status.HTTP_204_NO_CONTENT)
    return ReviewerRequestOut.of(request)


@router.post(
    "/prior-auth-requests/{request_id}/claim",
    response_model=ReviewerRequestOut,
    summary="Pick up a specific request",
    responses=error_responses(404, 409),
)
def claim(
    request_id: uuid.UUID,
    reviewer: ReviewerUser,
    session: Session = Depends(get_session),
    clock: Clock = Depends(get_clock),
) -> ReviewerRequestOut:
    """Once claimed, the request is yours until you decide it or an admin reassigns it."""
    return ReviewerRequestOut.of(review.claim(session, reviewer, request_id, clock))


@router.get(
    "/prior-auth-requests",
    response_model=list[ReviewerRequestOut],
    summary="Requests assigned to me",
)
def my_requests(
    reviewer: ReviewerUser,
    session: Session = Depends(get_session),
    status: RequestStatus = RequestStatus.IN_REVIEW,
    limit: Limit = 50,
    offset: Offset = 0,
) -> list[ReviewerRequestOut]:
    """Defaults to your open work (`in_review`). Pass a decided status to see your past decisions."""
    mine = (PriorAuthRequest.assigned_reviewer_id == reviewer.user_id,)
    rows = visibility.list_visible_requests(
        session, reviewer, status=status, limit=limit, offset=offset, extra_filters=mine
    )
    return [ReviewerRequestOut.of(r) for r in rows]


@router.get(
    "/prior-auth-requests/{request_id}",
    response_model=ReviewerRequestOut,
    summary="Get a request",
    responses=error_responses(404),
)
def get_request(
    request_id: uuid.UUID,
    reviewer: ReviewerUser,
    session: Session = Depends(get_session),
    clock: Clock = Depends(get_clock),
) -> ReviewerRequestOut:
    """Visible if it's in the queue (and you don't treat the patient), assigned to you, or decided by you."""
    return ReviewerRequestOut.of(visibility.get_visible_request(session, reviewer, request_id, clock.now()))


@router.post(
    "/prior-auth-requests/{request_id}/decision",
    response_model=ReviewerRequestOut,
    summary="Decide every procedure on a request",
    responses=error_responses(404, 409, 422),
)
def decide(
    request_id: uuid.UUID,
    body: DecisionIn,
    reviewer: ReviewerUser,
    session: Session = Depends(get_session),
    clock: Clock = Depends(get_clock),
) -> ReviewerRequestOut:
    """Approve or deny each procedure; every denial needs a reason. The whole decision is
    recorded at once and is final."""
    decisions = [LineDecision(d.service_line_id, d.outcome, d.denial_reason) for d in body.decisions]
    return ReviewerRequestOut.of(review.decide(session, reviewer, request_id, decisions, clock))
