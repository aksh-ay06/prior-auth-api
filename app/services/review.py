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

from sqlalchemy import Select, select
from sqlalchemy.orm import Session

from app.auth import Principal
from app.clock import Clock
from app.errors import (
    AlreadyDecided,
    CoverageEnded,
    FieldError,
    NotAssignedToYou,
    NotClaimable,
    NotFound,
    StaleVersion,
    ValidationFailed,
)
from app.models import LineOutcome, PriorAuthRequest, RequestStatus, Role, User
from app.services.audit import AuditAction, AuditTrail
from app.services.conflicts import ensure_reviewer_may_review, treats_member
from app.services.eligibility import coverage_periods
from app.services.notifications import NotificationOutbox
from app.services.visibility import WITH_DISPLAY_RELATIONS


@dataclass(frozen=True)
class LineDecision:
    service_line_id: uuid.UUID
    outcome: LineOutcome
    denial_reason: str | None = None


def queue_query(reviewer: Principal) -> Select[tuple[PriorAuthRequest]]:
    """Unclaimed requests this reviewer may pick up, oldest first."""
    return (
        select(PriorAuthRequest)
        .where(
            PriorAuthRequest.status == RequestStatus.PENDING_REVIEW,
            ~treats_member(reviewer.clinician_id, PriorAuthRequest.member_id),
        )
        .order_by(PriorAuthRequest.submitted_at, PriorAuthRequest.id)
        .options(*WITH_DISPLAY_RELATIONS)
    )


def overall_status(outcomes: list[LineOutcome]) -> RequestStatus:
    if all(outcome == LineOutcome.APPROVED for outcome in outcomes):
        return RequestStatus.APPROVED
    if all(outcome == LineOutcome.DENIED for outcome in outcomes):
        return RequestStatus.DENIED
    return RequestStatus.PARTIALLY_APPROVED


class ReviewService:
    def __init__(self, session: Session, clock: Clock, audit: AuditTrail, outbox: NotificationOutbox):
        self._session = session
        self._clock = clock
        self._audit = audit
        self._outbox = outbox

    # --- Claiming -------------------------------------------------------------------------

    def claim(self, reviewer: Principal, request_id: uuid.UUID) -> PriorAuthRequest:
        """Claim a specific request. Claiming one you already own changes nothing."""
        pa_request = self._lock_request(request_id)
        if self._is_owned_by(pa_request, reviewer):
            return pa_request
        if pa_request.status != RequestStatus.PENDING_REVIEW:
            raise NotClaimable(f"This request can't be claimed because it is `{pa_request.status}`.")
        ensure_reviewer_may_review(self._session, reviewer.clinician_id, pa_request)
        self._assign(pa_request, reviewer.user_id)
        self._audit.record(reviewer, AuditAction.CLAIMED, pa_request.id)
        return pa_request

    def claim_next(self, reviewer: Principal) -> PriorAuthRequest | None:
        """Claim the oldest eligible request; None if the queue is empty. SKIP LOCKED lets
        many reviewers pull at once without blocking on, or double-claiming, the same row."""
        pa_request = self._session.scalar(
            queue_query(reviewer).limit(1).with_for_update(of=PriorAuthRequest, skip_locked=True)
        )
        if pa_request is None:
            return None
        self._assign(pa_request, reviewer.user_id)
        self._audit.record(reviewer, AuditAction.CLAIMED, pa_request.id)
        return pa_request

    # --- Admin reassignment ---------------------------------------------------------------

    # Admins act on what they last saw. `seen_version` is the request's version at that time
    # (sent as If-Match); if anything changed since (another admin reassigned it, a reviewer
    # claimed it), the change is refused rather than silently overwriting the other one.

    def reassign(
        self, admin: Principal, request_id: uuid.UUID, reviewer_id: uuid.UUID, seen_version: int
    ) -> PriorAuthRequest:
        pa_request = self._lock_undecided_request(request_id)
        _ensure_unchanged_since(pa_request, seen_version)
        previous_reviewer_id = pa_request.assigned_reviewer_id
        reviewer = self._get_reviewer(reviewer_id)
        ensure_reviewer_may_review(self._session, reviewer.clinician_id, pa_request)
        self._assign(pa_request, reviewer.id)
        self._record_assignment_change(admin, pa_request, AuditAction.REASSIGNED, previous_reviewer_id)
        self._session.flush()  # writes the change and bumps `version` for the response's ETag
        return pa_request

    def return_to_queue(self, admin: Principal, request_id: uuid.UUID, seen_version: int) -> PriorAuthRequest:
        pa_request = self._lock_undecided_request(request_id)
        _ensure_unchanged_since(pa_request, seen_version)
        previous_reviewer_id = pa_request.assigned_reviewer_id
        pa_request.status = RequestStatus.PENDING_REVIEW
        pa_request.assigned_reviewer_id = None
        pa_request.assigned_at = None
        self._record_assignment_change(admin, pa_request, AuditAction.RETURNED_TO_QUEUE, previous_reviewer_id)
        self._session.flush()
        return pa_request

    # --- Decisions ------------------------------------------------------------------------

    def decide(
        self, reviewer: Principal, request_id: uuid.UUID, decisions: list[LineDecision]
    ) -> PriorAuthRequest:
        """Record the decision for every procedure on the request, all at once."""
        pa_request = self._lock_undecided_request(request_id)
        if not self._is_owned_by(pa_request, reviewer):
            raise NotAssignedToYou(
                "You can only decide requests assigned to you. Claim it from the queue first."
            )
        # Checked again at decision time: practice affiliations may have changed since the claim.
        ensure_reviewer_may_review(self._session, reviewer.clinician_id, pa_request)
        errors = _check_decisions(pa_request, decisions)
        if errors:
            raise ValidationFailed(errors)
        self._ensure_covered_if_approving(pa_request, decisions)

        self._apply_decisions(pa_request, reviewer, decisions)
        self._audit.record(
            reviewer, AuditAction.DECIDED, pa_request.id, details=_decision_summary(pa_request)
        )
        self._outbox.announce_decision(pa_request)
        return pa_request

    def _apply_decisions(
        self, pa_request: PriorAuthRequest, reviewer: Principal, decisions: list[LineDecision]
    ) -> None:
        now = self._clock.now()
        decision_by_line = {decision.service_line_id: decision for decision in decisions}
        for line in pa_request.service_lines:
            decision = decision_by_line[line.id]
            line.outcome = decision.outcome
            line.denial_reason = (
                decision.denial_reason.strip() if decision.outcome == LineOutcome.DENIED else None
            )
            line.decided_by_user_id = reviewer.user_id
            line.decided_at = now
        pa_request.status = overall_status([decision.outcome for decision in decisions])
        pa_request.decided_by_user_id = reviewer.user_id
        pa_request.decided_at = now

    def _ensure_covered_if_approving(
        self, pa_request: PriorAuthRequest, decisions: list[LineDecision]
    ) -> None:
        """Coverage was checked at submission, but it can end while the request waits in the
        queue. Approving care the member is no longer covered for would be a promise we can't
        keep, so approvals are refused; denying (with the reason) is still possible, so the
        request can be closed out."""
        approved = [i for i, decision in enumerate(decisions) if decision.outcome == LineOutcome.APPROVED]
        if not approved:
            return
        periods = coverage_periods(self._session, pa_request.member_id)
        if any(period.covers(pa_request.date_of_service) for period in periods):
            return
        dos = pa_request.date_of_service.isoformat()
        message = (
            f"The member's coverage no longer includes the date of service ({dos}), so this "
            "procedure can't be approved. Deny it with the reason, or contact eligibility if "
            "the coverage record is wrong."
        )
        raise CoverageEnded(
            f"The member is not covered on the date of service ({dos}). Approvals are not allowed.",
            [FieldError(f"decisions[{i}].outcome", CoverageEnded.code, message) for i in approved],
        )

    # --- Helpers --------------------------------------------------------------------------

    def _lock_request(self, request_id: uuid.UUID) -> PriorAuthRequest:
        pa_request = self._session.scalar(
            select(PriorAuthRequest)
            .where(PriorAuthRequest.id == request_id)
            .with_for_update(of=PriorAuthRequest)
        )
        if pa_request is None:
            raise NotFound("No prior authorization request with this ID.")
        return pa_request

    def _lock_undecided_request(self, request_id: uuid.UUID) -> PriorAuthRequest:
        pa_request = self._lock_request(request_id)
        if pa_request.status.is_decided:
            raise AlreadyDecided("This request has already been decided; decisions are final.")
        return pa_request

    def _get_reviewer(self, user_id: uuid.UUID) -> User:
        user = self._session.get(User, user_id)
        if user is None or user.role != Role.REVIEWER:
            raise ValidationFailed(
                [FieldError("reviewer_user_id", "not_a_reviewer", "No reviewer with this user ID.")]
            )
        return user

    def _assign(self, pa_request: PriorAuthRequest, reviewer_id: uuid.UUID) -> None:
        pa_request.status = RequestStatus.IN_REVIEW
        pa_request.assigned_reviewer_id = reviewer_id
        pa_request.assigned_at = self._clock.now()

    def _record_assignment_change(
        self,
        admin: Principal,
        pa_request: PriorAuthRequest,
        action: AuditAction,
        previous_reviewer_id: uuid.UUID | None,
    ) -> None:
        details = {
            "from_reviewer_user_id": _str_or_none(previous_reviewer_id),
            "to_reviewer_user_id": _str_or_none(pa_request.assigned_reviewer_id),
        }
        self._audit.record(admin, action, pa_request.id, details=details)

    @staticmethod
    def _is_owned_by(pa_request: PriorAuthRequest, reviewer: Principal) -> bool:
        return (
            pa_request.status == RequestStatus.IN_REVIEW
            and pa_request.assigned_reviewer_id == reviewer.user_id
        )


def _ensure_unchanged_since(pa_request: PriorAuthRequest, seen_version: int) -> None:
    if pa_request.version != seen_version:
        raise StaleVersion(
            f"This request changed after you loaded it (you saw version {seen_version}; it is now "
            f"version {pa_request.version}). Reload it, check its current assignment, and retry "
            "with the new ETag in If-Match if the change is still needed."
        )


def _check_decisions(pa_request: PriorAuthRequest, decisions: list[LineDecision]) -> list[FieldError]:
    return [
        *_check_each_decision(pa_request, decisions),
        *_check_every_line_decided(pa_request, decisions),
    ]


def _check_each_decision(pa_request: PriorAuthRequest, decisions: list[LineDecision]) -> list[FieldError]:
    errors: list[FieldError] = []
    line_ids = {line.id for line in pa_request.service_lines}
    seen: set[uuid.UUID] = set()
    for index, decision in enumerate(decisions):
        path = f"decisions[{index}]"
        if decision.service_line_id not in line_ids:
            errors.append(
                FieldError(
                    f"{path}.service_line_id",
                    "unknown_service_line",
                    "This procedure is not on this request.",
                )
            )
        elif decision.service_line_id in seen:
            errors.append(
                FieldError(
                    f"{path}.service_line_id",
                    "duplicate_decision",
                    "This procedure already has a decision earlier in the list.",
                )
            )
        seen.add(decision.service_line_id)
        errors.extend(_check_reason(path, decision))
    return errors


def _check_reason(path: str, decision: LineDecision) -> list[FieldError]:
    has_reason = bool(decision.denial_reason and decision.denial_reason.strip())
    if decision.outcome == LineOutcome.DENIED and not has_reason:
        return [FieldError(f"{path}.denial_reason", "denial_reason_required", "Every denial needs a reason.")]
    if decision.outcome == LineOutcome.APPROVED and decision.denial_reason is not None:
        return [
            FieldError(
                f"{path}.denial_reason",
                "reason_on_approval",
                "Only denials take a reason. Remove it, or change the outcome to denied.",
            )
        ]
    return []


def _check_every_line_decided(
    pa_request: PriorAuthRequest, decisions: list[LineDecision]
) -> list[FieldError]:
    decided = {decision.service_line_id for decision in decisions}
    return [
        FieldError(
            "decisions",
            "missing_decision",
            f"Procedure {line.code} (service line {line.id}) has no decision. Every "
            "procedure must be decided in the same submission.",
        )
        for line in pa_request.service_lines
        if line.id not in decided
    ]


def _decision_summary(pa_request: PriorAuthRequest) -> dict:
    return {
        "status": pa_request.status.value,
        "lines": [
            {"service_line_id": str(line.id), "code": line.code, "outcome": line.outcome.value}
            for line in pa_request.service_lines
        ],
    }


def _str_or_none(value: uuid.UUID | None) -> str | None:
    return str(value) if value else None
