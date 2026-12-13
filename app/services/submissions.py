"""Submitting a prior authorization request (provider offices and partner systems)."""

import hashlib
import json
import uuid
from dataclasses import asdict, dataclass
from datetime import date

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.clock import Clock
from app.domain.submission_rules import (
    AcceptedSubmission,
    MemberFacts,
    SubmissionDraft,
    check_submission,
)
from app.errors import DuplicateRequest, FieldError, IdempotencyKeyReused
from app.models import (
    Member,
    PatientPracticeLink,
    Practice,
    PriorAuthRequest,
    RequestStatus,
    ServiceLine,
)
from app.services.attempts import AttemptLog, SubmissionContext
from app.services.audit import AuditAction, AuditTrail
from app.services.eligibility import coverage_periods


@dataclass(frozen=True)
class SubmissionResult:
    pa_request: PriorAuthRequest
    created: bool  # False when an idempotent retry returned an earlier request


class SubmissionService:
    def __init__(self, session: Session, clock: Clock, audit: AuditTrail, attempts: AttemptLog):
        self._session = session
        self._clock = clock
        self._audit = audit
        self._attempts = attempts

    def submit(self, context: SubmissionContext, draft: SubmissionDraft) -> SubmissionResult:
        """Create a request, or return the original for a retried Idempotency-Key.

        Stages the request and its accepted/replayed attempt record in the caller's
        transaction. Raises an ApiError when the submission is rejected; recording that
        rejection is the caller's job, once this transaction has been rolled back."""
        existing = self._find_by_idempotency_key(context)
        if existing is not None:
            return self._replay(context, existing, draft)
        return self._create(context, draft)

    def _create(self, context: SubmissionContext, draft: SubmissionDraft) -> SubmissionResult:
        accepted = self._validate(context, draft)
        self._lock_member(accepted.member_id)
        # A concurrent retry with the same key may have committed while we waited for the lock.
        existing = self._find_by_idempotency_key(context)
        if existing is not None:
            return self._replay(context, existing, draft)
        self._reject_duplicates(context, draft.date_of_service, accepted)
        pa_request = self._build_request(context, draft, accepted)
        try:
            self._insert(pa_request)
        except IntegrityError:
            # Lost a race with a concurrent submission that used the same idempotency key.
            existing = self._find_by_idempotency_key(context)
            if existing is None:
                raise
            return self._replay(context, existing, draft)

        self._audit.record(
            context.office,
            AuditAction.SUBMITTED,
            pa_request.id,
            details={"service_line_count": len(pa_request.service_lines)},
        )
        self._attempts.stage_accepted(context, pa_request.id)
        return SubmissionResult(pa_request, created=True)

    def _validate(self, context: SubmissionContext, draft: SubmissionDraft) -> AcceptedSubmission:
        practice = self._session.get_one(Practice, context.office.require_practice_id())
        member = self._member_facts(draft.member_number, practice.id)
        return check_submission(draft, self._clock.today_in(practice.timezone), member)

    def _lock_member(self, member_id: uuid.UUID) -> None:
        """Serialize submissions for one member until this transaction ends, so two concurrent
        submissions can't both pass the duplicate check. FOR NO KEY UPDATE doesn't block the
        foreign-key checks of inserts that reference the member, only other submitters."""
        self._session.execute(select(Member.id).where(Member.id == member_id).with_for_update(key_share=True))

    def _reject_duplicates(
        self, context: SubmissionContext, date_of_service: date, accepted: AcceptedSubmission
    ) -> None:
        """One request per member, procedure and date of service, whatever its status.

        Open: the office should wait for (or ask about) the existing request. Decided: the
        decision is final, and a denial is challenged through an appeal, not by resubmitting.
        A genuinely separate episode of care has a different date of service."""
        codes = [line.code for line in accepted.lines]
        rows = self._session.execute(
            select(
                ServiceLine.code, PriorAuthRequest.id, PriorAuthRequest.practice_id, PriorAuthRequest.status
            )
            .join(ServiceLine.request)
            .where(
                PriorAuthRequest.member_id == accepted.member_id,
                PriorAuthRequest.date_of_service == date_of_service,
                ServiceLine.code.in_(codes),
            )
        )
        existing_by_code = {row.code: row for row in rows}
        errors = [
            _duplicate_error(index, line.code, date_of_service, existing_by_code[line.code], context)
            for index, line in enumerate(accepted.lines)
            if line.code in existing_by_code
        ]
        if errors:
            raise DuplicateRequest(
                "The member already has a prior authorization request for some of these "
                "procedures on this date of service. See `details`.",
                errors,
            )

    def _build_request(
        self, context: SubmissionContext, draft: SubmissionDraft, accepted: AcceptedSubmission
    ) -> PriorAuthRequest:
        return PriorAuthRequest(
            id=uuid.uuid4(),
            member_id=accepted.member_id,
            practice_id=context.office.practice_id,
            submitted_by_user_id=context.office.user_id,
            submitted_at=self._clock.now(),
            diagnosis_code=accepted.diagnosis_code,
            date_of_service=draft.date_of_service,
            clinical_note=draft.clinical_note,
            status=RequestStatus.PENDING_REVIEW,
            idempotency_key=context.idempotency_key,
            payload_fingerprint=_fingerprint(draft) if context.idempotency_key else None,
            service_lines=[
                ServiceLine(
                    id=uuid.uuid4(),
                    line_number=number,
                    code=line.code,
                    code_system=line.code_system,
                    units=line.units,
                )
                for number, line in enumerate(accepted.lines, start=1)
            ],
        )

    def _insert(self, pa_request: PriorAuthRequest) -> None:
        """Insert now, inside a savepoint: the unique (practice, idempotency key) index is
        checked here, and a violation must not abort the surrounding transaction."""
        with self._session.begin_nested():
            self._session.add(pa_request)
            self._session.flush()

    def _replay(
        self, context: SubmissionContext, existing: PriorAuthRequest, draft: SubmissionDraft
    ) -> SubmissionResult:
        if existing.payload_fingerprint != _fingerprint(draft):
            message = (
                "This Idempotency-Key was already used for a different request body. "
                "Use a new key for a new submission."
            )
            raise IdempotencyKeyReused(
                message, [FieldError("Idempotency-Key", IdempotencyKeyReused.code, message)]
            )
        self._attempts.stage_replayed(context, existing.id)
        return SubmissionResult(existing, created=False)

    def _find_by_idempotency_key(self, context: SubmissionContext) -> PriorAuthRequest | None:
        if context.idempotency_key is None:
            return None
        return self._session.scalar(
            select(PriorAuthRequest).where(
                PriorAuthRequest.practice_id == context.office.practice_id,
                PriorAuthRequest.idempotency_key == context.idempotency_key,
            )
        )

    def _member_facts(self, member_number: str, practice_id: uuid.UUID) -> MemberFacts:
        member_id = self._session.scalar(
            select(Member.id)
            .join(PatientPracticeLink, PatientPracticeLink.member_id == Member.id)
            .where(
                Member.member_number == member_number.strip().upper(),
                PatientPracticeLink.practice_id == practice_id,
            )
        )
        if member_id is None:
            return MemberFacts(member_id=None, coverages=[])
        return MemberFacts(member_id=member_id, coverages=coverage_periods(self._session, member_id))


def _duplicate_error(
    index: int, code: str, date_of_service: date, existing, context: SubmissionContext
) -> FieldError:
    if existing.practice_id == context.office.practice_id:
        where = f"request {existing.id}, currently `{existing.status}`"
    else:
        where = "submitted by another practice"  # don't disclose another practice's records
    return FieldError(
        f"service_lines[{index}].code",
        DuplicateRequest.code,
        f"The member already has a request for {code} on {date_of_service.isoformat()} ({where}). "
        "Follow that request instead of resubmitting; to challenge a denial, file an appeal.",
    )


def _fingerprint(draft: SubmissionDraft) -> str:
    canonical = json.dumps(asdict(draft), sort_keys=True, default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()
