"""Reviewer workflow: queue, claiming, decisions, and admin reassignment.

State machine:

    pending_review --claim--> in_review --decide--> approved | denied | partially_approved
          ^                      |  ^
          +--return to queue-----+  +--reassign (admin)

Decided is terminal (decisions are final; appeals are a separate process). The database
enforces that too, with a trigger.
"""

import uuid
from dataclasses import dataclass

from sqlalchemy import exists, select
from sqlalchemy.orm import Session

from app.auth import Principal
from app.clock import Clock
from app.errors import Conflict, FieldError, NotFound, ValidationFailed
from app.models import (
    ClinicianPractice,
    LineOutcome,
    Notification,
    PatientPracticeLink,
    PriorAuthRequest,
    RequestStatus,
    Role,
    User,
)
from app.services import audit
from app.services.audit import AuditAction

# --- Conflict of interest ---------------------------------------------------------------
#
# "A reviewer must never review a request for a patient they treat." We don't have a record
# of individual treatment relationships, only patient-practice links and the practices a
# clinician works at. So we use the conservative reading: a reviewer is conflicted if they
# work at ANY practice the patient is linked to (not only the submitting practice).


def treats_member_clause(clinician_id: uuid.UUID | None, member_id_column):
    """SQL boolean: the clinician works at a practice the member is linked to."""
    if clinician_id is None:
        return None
    return exists().where(
        PatientPracticeLink.member_id == member_id_column,
        PatientPracticeLink.practice_id == ClinicianPractice.practice_id,
        ClinicianPractice.clinician_id == clinician_id,
    )


def reviewer_treats_member(session: Session, reviewer: User | Principal, member_id: uuid.UUID) -> bool:
    clause = treats_member_clause(reviewer.clinician_id, member_id)
    return clause is not None and bool(session.scalar(select(clause)))


def _ensure_no_conflict(session: Session, reviewer: User | Principal, request: PriorAuthRequest) -> None:
    if reviewer_treats_member(session, reviewer, request.member_id):
        raise Conflict(
            "This reviewer treats the patient on this request (they work at a practice the "
            "patient is linked to) and must not review it.",
            code="reviewer_conflict_of_interest",
        )


# --- Queue ------------------------------------------------------------------------------


def queue_query(reviewer: Principal):
    """Unclaimed requests this reviewer may pick up, oldest first."""
    query = select(PriorAuthRequest).where(PriorAuthRequest.status == RequestStatus.PENDING_REVIEW)
    conflict = treats_member_clause(reviewer.clinician_id, PriorAuthRequest.member_id)
    if conflict is not None:
        query = query.where(~conflict)
    return query.order_by(PriorAuthRequest.submitted_at, PriorAuthRequest.id)


def claim(session: Session, reviewer: Principal, request_id: uuid.UUID, clock: Clock) -> PriorAuthRequest:
    request = session.scalar(
        select(PriorAuthRequest).where(PriorAuthRequest.id == request_id).with_for_update(of=PriorAuthRequest)
    )
    if request is None:
        raise NotFound("No prior authorization request with this ID.")
    if request.status == RequestStatus.IN_REVIEW and request.assigned_reviewer_id == reviewer.user_id:
        session.rollback()
        return request  # already yours; claiming again is a no-op
    if request.status != RequestStatus.PENDING_REVIEW:
        raise Conflict(
            f"This request can't be claimed because it is `{request.status}`.", code="not_claimable"
        )
    _ensure_no_conflict(session, reviewer, request)
    _assign(session, request, reviewer.user_id, clock)
    audit.record(session, reviewer, AuditAction.CLAIMED, clock.now(), request_id=request.id)
    session.commit()
    return request


def claim_next(session: Session, reviewer: Principal, clock: Clock) -> PriorAuthRequest | None:
    """Claim the oldest eligible request. SKIP LOCKED lets many reviewers pull from the
    queue at once without blocking on, or double-claiming, the same row."""
    request = session.scalar(queue_query(reviewer).limit(1).with_for_update(of=PriorAuthRequest, skip_locked=True))
    if request is None:
        session.rollback()
        return None
    _assign(session, request, reviewer.user_id, clock)
    audit.record(session, reviewer, AuditAction.CLAIMED, clock.now(), request_id=request.id)
    session.commit()
    return request


def _assign(session: Session, request: PriorAuthRequest, reviewer_id: uuid.UUID, clock: Clock) -> None:
    request.status = RequestStatus.IN_REVIEW
    request.assigned_reviewer_id = reviewer_id
    request.assigned_at = clock.now()


# --- Admin reassignment -----------------------------------------------------------------


def reassign(
    session: Session,
    admin: Principal,
    request_id: uuid.UUID,
    new_reviewer_id: uuid.UUID | None,
    clock: Clock,
) -> PriorAuthRequest:
    """Hand a request to another reviewer, or (new_reviewer_id=None) put it back in the queue."""
    request = session.scalar(
        select(PriorAuthRequest).where(PriorAuthRequest.id == request_id).with_for_update(of=PriorAuthRequest)
    )
    if request is None:
        raise NotFound("No prior authorization request with this ID.")
    if request.status.is_decided:
        raise Conflict("Decided requests can't be reassigned; decisions are final.", code="already_decided")

    previous = request.assigned_reviewer_id
    now = clock.now()
    if new_reviewer_id is None:
        request.status = RequestStatus.PENDING_REVIEW
        request.assigned_reviewer_id = None
        request.assigned_at = None
        action = AuditAction.RETURNED_TO_QUEUE
    else:
        reviewer = session.get(User, new_reviewer_id)
        if reviewer is None or reviewer.role != Role.REVIEWER:
            raise ValidationFailed(
                [FieldError("reviewer_user_id", "not_a_reviewer", "No reviewer with this user ID.")]
            )
        _ensure_no_conflict(session, reviewer, request)
        _assign(session, request, reviewer.id, clock)
        action = AuditAction.REASSIGNED

    audit.record(
        session,
        admin,
        action,
        now,
        request_id=request.id,
        details={
            "from_reviewer_user_id": str(previous) if previous else None,
            "to_reviewer_user_id": str(new_reviewer_id) if new_reviewer_id else None,
        },
    )
    session.commit()
    return request


# --- Decisions --------------------------------------------------------------------------


@dataclass(frozen=True)
class LineDecision:
    service_line_id: uuid.UUID
    outcome: LineOutcome
    denial_reason: str | None = None


def decide(
    session: Session,
    reviewer: Principal,
    request_id: uuid.UUID,
    decisions: list[LineDecision],
    clock: Clock,
) -> PriorAuthRequest:
    """Record the decision for every procedure on the request, all at once."""
    request = session.scalar(
        select(PriorAuthRequest).where(PriorAuthRequest.id == request_id).with_for_update(of=PriorAuthRequest)
    )
    if request is None:
        raise NotFound("No prior authorization request with this ID.")
    if request.status.is_decided:
        raise Conflict("This request has already been decided; decisions are final.", code="already_decided")
    if request.status != RequestStatus.IN_REVIEW or request.assigned_reviewer_id != reviewer.user_id:
        raise Conflict(
            "You can only decide requests assigned to you. Claim it from the queue first.",
            code="not_assigned_to_you",
        )
    # Checked again at decision time: practice affiliations may have changed since the claim.
    _ensure_no_conflict(session, reviewer, request)

    errors = _check_decisions(request, decisions)
    if errors:
        raise ValidationFailed(errors)

    now = clock.now()
    by_line = {d.service_line_id: d for d in decisions}
    for line in request.service_lines:
        d = by_line[line.id]
        line.outcome = d.outcome
        line.denial_reason = d.denial_reason.strip() if d.outcome == LineOutcome.DENIED else None
        line.decided_by_user_id = reviewer.user_id
        line.decided_at = now

    request.status = overall_status([d.outcome for d in decisions])
    request.decided_by_user_id = reviewer.user_id
    request.decided_at = now

    audit.record(
        session,
        reviewer,
        AuditAction.DECIDED,
        now,
        request_id=request.id,
        details={
            "status": request.status.value,
            "lines": [
                {"service_line_id": str(line.id), "code": line.code, "outcome": line.outcome.value}
                for line in request.service_lines
            ],
        },
    )
    session.add(
        Notification(
            created_at=now,
            practice_id=request.practice_id,
            request_id=request.id,
            event_type="request.decided",
            payload={"request_id": str(request.id), "status": request.status.value},
        )
    )
    session.commit()
    return request


def overall_status(outcomes: list[LineOutcome]) -> RequestStatus:
    if all(o == LineOutcome.APPROVED for o in outcomes):
        return RequestStatus.APPROVED
    if all(o == LineOutcome.DENIED for o in outcomes):
        return RequestStatus.DENIED
    return RequestStatus.PARTIALLY_APPROVED


def _check_decisions(request: PriorAuthRequest, decisions: list[LineDecision]) -> list[FieldError]:
    errors: list[FieldError] = []
    line_ids = {line.id for line in request.service_lines}
    seen: set[uuid.UUID] = set()
    for i, d in enumerate(decisions):
        path = f"decisions[{i}]"
        if d.service_line_id not in line_ids:
            errors.append(
                FieldError(f"{path}.service_line_id", "unknown_service_line", "This procedure is not on this request.")
            )
        elif d.service_line_id in seen:
            errors.append(
                FieldError(
                    f"{path}.service_line_id",
                    "duplicate_decision",
                    "This procedure already has a decision earlier in the list.",
                )
            )
        seen.add(d.service_line_id)
        has_reason = bool(d.denial_reason and d.denial_reason.strip())
        if d.outcome == LineOutcome.DENIED and not has_reason:
            errors.append(
                FieldError(f"{path}.denial_reason", "denial_reason_required", "Every denial needs a reason.")
            )
        if d.outcome == LineOutcome.APPROVED and d.denial_reason is not None:
            errors.append(
                FieldError(
                    f"{path}.denial_reason",
                    "reason_on_approval",
                    "Only denials take a reason. Remove it, or change the outcome to denied.",
                )
            )
    for line in request.service_lines:
        if line.id not in seen:
            errors.append(
                FieldError(
                    "decisions",
                    "missing_decision",
                    f"Procedure {line.code} (service line {line.id}) has no decision. Every "
                    "procedure must be decided in the same submission.",
                )
            )
    return errors
