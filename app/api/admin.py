"""API for operations admins: oversight, reassignment, audit, and support tooling."""

import uuid
from datetime import date, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api.common import STANDARD_ERRORS, InputModel, Limit, Offset, error_responses
from app.auth import Principal, require_role
from app.clock import Clock, get_clock
from app.db import get_session
from app.models import (
    AuditEvent,
    LineOutcome,
    PriorAuthRequest,
    RequestStatus,
    Role,
    SubmissionAttempt,
    User,
)
from app.services import review, visibility

router = APIRouter(prefix="/v1/admin", tags=["Operations admins"], responses=STANDARD_ERRORS)
AdminUser = Annotated[Principal, Depends(require_role(Role.ADMIN))]


class AdminServiceLineOut(BaseModel):
    id: uuid.UUID
    code: str
    code_system: str
    units: int
    outcome: LineOutcome | None
    denial_reason: str | None
    decided_by_user_id: uuid.UUID | None
    decided_at: datetime | None


class AdminRequestOut(BaseModel):
    id: uuid.UUID
    status: RequestStatus
    member_number: str
    practice_id: uuid.UUID
    practice_name: str
    submitted_by_user_id: uuid.UUID
    submitted_at: datetime
    diagnosis_code: str
    date_of_service: date
    clinical_note: str | None
    assigned_reviewer_user_id: uuid.UUID | None
    assigned_at: datetime | None
    decided_by_user_id: uuid.UUID | None
    decided_at: datetime | None
    service_lines: list[AdminServiceLineOut]

    @classmethod
    def of(cls, r: PriorAuthRequest) -> "AdminRequestOut":
        return cls(
            id=r.id,
            status=r.status,
            member_number=r.member.member_number,
            practice_id=r.practice_id,
            practice_name=r.practice.name,
            submitted_by_user_id=r.submitted_by_user_id,
            submitted_at=r.submitted_at,
            diagnosis_code=r.diagnosis_code,
            date_of_service=r.date_of_service,
            clinical_note=r.clinical_note,
            assigned_reviewer_user_id=r.assigned_reviewer_id,
            assigned_at=r.assigned_at,
            decided_by_user_id=r.decided_by_user_id,
            decided_at=r.decided_at,
            service_lines=[
                AdminServiceLineOut(
                    id=l.id,
                    code=l.code,
                    code_system=l.code_system,
                    units=l.units,
                    outcome=l.outcome,
                    denial_reason=l.denial_reason,
                    decided_by_user_id=l.decided_by_user_id,
                    decided_at=l.decided_at,
                )
                for l in r.service_lines
            ],
        )


class AuditEventOut(BaseModel):
    id: int
    occurred_at: datetime
    actor_user_id: uuid.UUID
    actor_display_name: str
    actor_role: str
    action: str
    correlation_id: str | None
    details: dict[str, Any]


class AssignmentIn(InputModel):
    reviewer_user_id: uuid.UUID | None = Field(
        description="Reviewer to hand the request to, or null to put it back in the queue."
    )


class SubmissionAttemptOut(BaseModel):
    id: int
    occurred_at: datetime
    correlation_id: str
    user_id: uuid.UUID | None
    practice_id: uuid.UUID | None
    idempotency_key: str | None
    outcome: str
    http_status: int
    request_id: uuid.UUID | None
    errors: list[dict[str, Any]]


class ReviewerWorkloadOut(BaseModel):
    reviewer_user_id: uuid.UUID
    display_name: str
    open_requests: int
    oldest_assigned_at: datetime | None


@router.get("/prior-auth-requests", response_model=list[AdminRequestOut], summary="Search all requests")
def list_requests(
    admin: AdminUser,
    session: Session = Depends(get_session),
    status: RequestStatus | None = None,
    practice_id: uuid.UUID | None = None,
    reviewer_user_id: uuid.UUID | None = None,
    limit: Limit = 50,
    offset: Offset = 0,
) -> list[AdminRequestOut]:
    filters = []
    if practice_id:
        filters.append(PriorAuthRequest.practice_id == practice_id)
    if reviewer_user_id:
        filters.append(PriorAuthRequest.assigned_reviewer_id == reviewer_user_id)
    rows = visibility.list_visible_requests(
        session, admin, status=status, limit=limit, offset=offset, extra_filters=tuple(filters)
    )
    return [AdminRequestOut.of(r) for r in rows]


@router.get(
    "/prior-auth-requests/{request_id}",
    response_model=AdminRequestOut,
    summary="Get any request",
    responses=error_responses(404),
)
def get_request(
    request_id: uuid.UUID,
    admin: AdminUser,
    session: Session = Depends(get_session),
    clock: Clock = Depends(get_clock),
) -> AdminRequestOut:
    return AdminRequestOut.of(visibility.get_visible_request(session, admin, request_id, clock.now()))


@router.get(
    "/prior-auth-requests/{request_id}/audit-trail",
    response_model=list[AuditEventOut],
    summary="Every step taken on a request: who did what, and when",
    responses=error_responses(404),
)
def audit_trail(
    request_id: uuid.UUID,
    admin: AdminUser,
    session: Session = Depends(get_session),
    clock: Clock = Depends(get_clock),
) -> list[AuditEventOut]:
    visibility.get_visible_request(session, admin, request_id, clock.now())  # 404s, and logs the access
    rows = session.execute(
        select(AuditEvent, User.display_name)
        .join(User, User.id == AuditEvent.actor_user_id)
        .where(AuditEvent.request_id == request_id)
        .order_by(AuditEvent.id)
    )
    return [
        AuditEventOut(
            id=e.id,
            occurred_at=e.occurred_at,
            actor_user_id=e.actor_user_id,
            actor_display_name=name,
            actor_role=e.actor_role,
            action=e.action,
            correlation_id=e.correlation_id,
            details=e.details,
        )
        for e, name in rows
    ]


@router.put(
    "/prior-auth-requests/{request_id}/assignment",
    response_model=AdminRequestOut,
    summary="Reassign a request, or return it to the queue",
    responses=error_responses(404, 409, 422),
)
def reassign(
    request_id: uuid.UUID,
    body: AssignmentIn,
    admin: AdminUser,
    session: Session = Depends(get_session),
    clock: Clock = Depends(get_clock),
) -> AdminRequestOut:
    return AdminRequestOut.of(review.reassign(session, admin, request_id, body.reviewer_user_id, clock))


@router.get(
    "/submission-attempts",
    response_model=list[SubmissionAttemptOut],
    summary="Support: find what happened to a submission",
)
def submission_attempts(
    admin: AdminUser,
    session: Session = Depends(get_session),
    correlation_id: str | None = None,
    practice_id: uuid.UUID | None = None,
    outcome: Annotated[str | None, Query(pattern="^(accepted|rejected|replayed)$")] = None,
    since: datetime | None = None,
    limit: Limit = 50,
    offset: Offset = 0,
) -> list[SubmissionAttemptOut]:
    """Every call to the submission endpoint is recorded, accepted or not, with the errors we
    returned (never the submitted clinical content). Search by the office's practice and
    time window, or by the `X-Correlation-ID` the office received."""
    query = select(SubmissionAttempt)
    if correlation_id:
        query = query.where(SubmissionAttempt.correlation_id == correlation_id)
    if practice_id:
        query = query.where(SubmissionAttempt.practice_id == practice_id)
    if outcome:
        query = query.where(SubmissionAttempt.outcome == outcome)
    if since:
        query = query.where(SubmissionAttempt.occurred_at >= since)
    rows = session.scalars(query.order_by(SubmissionAttempt.id.desc()).limit(limit).offset(offset))
    return [SubmissionAttemptOut.model_validate(a, from_attributes=True) for a in rows]


@router.get(
    "/reviewer-workload",
    response_model=list[ReviewerWorkloadOut],
    summary="Open requests per reviewer",
)
def reviewer_workload(admin: AdminUser, session: Session = Depends(get_session)) -> list[ReviewerWorkloadOut]:
    """Every reviewer, including those with nothing open, busiest first."""
    open_work = (
        select(
            PriorAuthRequest.assigned_reviewer_id.label("reviewer_id"),
            func.count().label("open_requests"),
            func.min(PriorAuthRequest.assigned_at).label("oldest_assigned_at"),
        )
        .where(PriorAuthRequest.status == RequestStatus.IN_REVIEW)
        .group_by(PriorAuthRequest.assigned_reviewer_id)
        .subquery()
    )
    rows = session.execute(
        select(User.id, User.display_name, open_work.c.open_requests, open_work.c.oldest_assigned_at)
        .outerjoin(open_work, open_work.c.reviewer_id == User.id)
        .where(User.role == Role.REVIEWER)
        .order_by(func.coalesce(open_work.c.open_requests, 0).desc(), User.display_name)
    )
    return [
        ReviewerWorkloadOut(
            reviewer_user_id=uid,
            display_name=name,
            open_requests=count or 0,
            oldest_assigned_at=oldest,
        )
        for uid, name, count, oldest in rows
    ]
