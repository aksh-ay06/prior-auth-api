"""Submitting a prior authorization request (provider offices and partner systems)."""

import hashlib
import json
import uuid
from dataclasses import asdict, dataclass

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.clock import Clock
from app.domain.submission_rules import (
    AcceptedSubmission,
    CoveragePeriod,
    MemberFacts,
    SubmissionDraft,
    check_submission,
)
from app.errors import ApiError, FieldError, IdempotencyKeyReused
from app.models import (
    Coverage,
    Member,
    PatientPracticeLink,
    Practice,
    PriorAuthRequest,
    RequestStatus,
    ServiceLine,
)
from app.services.attempts import AttemptLog, SubmissionContext
from app.services.audit import AuditAction, AuditTrail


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

        Every call leaves a submission-attempt record, whatever the outcome."""
        try:
            existing = self._find_by_idempotency_key(context)
            if existing is not None:
                return self._replay(context, existing, draft)
            return self._create(context, draft)
        except ApiError as rejection:
            self._attempts.record_rejection(context, rejection.status_code, rejection.details)
            raise

    def _create(self, context: SubmissionContext, draft: SubmissionDraft) -> SubmissionResult:
        accepted = self._validate(context, draft)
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
        self._attempts.stage_accepted(self._session, context, pa_request.id)
        return SubmissionResult(pa_request, created=True)

    def _validate(self, context: SubmissionContext, draft: SubmissionDraft) -> AcceptedSubmission:
        practice = self._session.get_one(Practice, context.office.require_practice_id())
        member = self._member_facts(draft.member_number, practice.id)
        return check_submission(draft, self._clock.today_in(practice.timezone), member)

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
        self._attempts.stage_replayed(self._session, context, existing.id)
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
        coverages = self._session.scalars(select(Coverage).where(Coverage.member_id == member_id))
        return MemberFacts(
            member_id=member_id,
            coverages=[CoveragePeriod(coverage.start_date, coverage.end_date) for coverage in coverages],
        )


def _fingerprint(draft: SubmissionDraft) -> str:
    canonical = json.dumps(asdict(draft), sort_keys=True, default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()
