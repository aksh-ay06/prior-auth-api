"""Submitting a prior authorization request (provider offices and partner systems)."""

import hashlib
import json
import uuid
from dataclasses import asdict
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth import Principal
from app.clock import Clock
from app.db import SessionLocal
from app.domain.submission_rules import (
    CoveragePeriod,
    MemberFacts,
    SubmissionDraft,
    check_submission,
)
from app.errors import Conflict, FieldError, ValidationFailed
from app.models import (
    Coverage,
    Member,
    PatientPracticeLink,
    Practice,
    PriorAuthRequest,
    RequestStatus,
    ServiceLine,
    SubmissionAttempt,
)
from app.request_context import correlation_id_var
from app.services import audit
from app.services.audit import AuditAction


def submit(
    session: Session,
    office: Principal,
    draft: SubmissionDraft,
    clock: Clock,
    idempotency_key: str | None = None,
) -> tuple[PriorAuthRequest, bool]:
    """Create a request. Returns (request, created); created is False for an idempotent replay.

    Every call leaves a SubmissionAttempt row, whatever the outcome, for the support desk."""
    assert office.practice_id is not None
    now = clock.now()
    fingerprint = _fingerprint(draft) if idempotency_key else None

    if idempotency_key:
        existing = _find_by_idempotency_key(session, office.practice_id, idempotency_key)
        if existing is not None:
            return _replay(session, office, existing, idempotency_key, fingerprint, now), False

    practice = session.get(Practice, office.practice_id)
    assert practice is not None
    member = _find_linked_member(session, draft.member_number, office.practice_id)
    facts = MemberFacts(
        linked=member is not None,
        coverages=_coverage_periods(session, member.id) if member else [],
    )

    normalized, errors = check_submission(draft, clock.today_in(practice.timezone), facts)
    if errors:
        session.rollback()
        record_rejected_attempt(office, idempotency_key, errors, http_status=422, at=now)
        raise ValidationFailed(errors)
    assert normalized is not None and member is not None

    request = PriorAuthRequest(
        id=uuid.uuid4(),
        member_id=member.id,
        practice_id=office.practice_id,
        submitted_by_user_id=office.user_id,
        submitted_at=now,
        diagnosis_code=normalized.diagnosis_code,
        date_of_service=draft.date_of_service,
        clinical_note=draft.clinical_note,
        status=RequestStatus.PENDING_REVIEW,
        idempotency_key=idempotency_key,
        payload_fingerprint=fingerprint,
    )
    request.service_lines = [
        ServiceLine(
            id=uuid.uuid4(),
            line_number=n,
            code=line.code,
            code_system=line.code_system,
            units=line.units,
        )
        for n, line in enumerate(normalized.lines, start=1)
    ]
    session.add(request)
    try:
        # Flush first: the audit event and attempt rows reference the request row, and the
        # unique (practice, idempotency key) index is checked here.
        session.flush()
    except IntegrityError:
        # Lost a race with a concurrent submission that used the same idempotency key.
        session.rollback()
        existing = (
            _find_by_idempotency_key(session, office.practice_id, idempotency_key)
            if idempotency_key
            else None
        )
        if existing is None:
            raise
        return _replay(session, office, existing, idempotency_key, fingerprint, now), False

    audit.record(
        session,
        office,
        AuditAction.SUBMITTED,
        now,
        request_id=request.id,
        details={"service_line_count": len(request.service_lines)},
    )
    session.add(_attempt(office, idempotency_key, "accepted", 201, now, request_id=request.id))
    session.commit()
    return request, True


def record_rejected_attempt(
    office: Principal | None,
    idempotency_key: str | None,
    errors: list[FieldError],
    http_status: int,
    at: datetime,
) -> None:
    """Persist a rejected attempt in its own transaction (the caller's is being rolled back)."""
    with SessionLocal() as session:
        session.add(_attempt(office, idempotency_key, "rejected", http_status, at, errors=errors))
        session.commit()


def _replay(
    session: Session,
    office: Principal,
    existing: PriorAuthRequest,
    idempotency_key: str,
    fingerprint: str | None,
    now: datetime,
) -> PriorAuthRequest:
    if existing.payload_fingerprint != fingerprint:
        error = Conflict(
            "This Idempotency-Key was already used for a different request body. Use a new key "
            "for a new submission.",
            code="idempotency_key_reused",
        )
        session.rollback()
        record_rejected_attempt(
            office,
            idempotency_key,
            [FieldError("Idempotency-Key", error.code, error.message)],
            http_status=409,
            at=now,
        )
        raise error
    session.add(_attempt(office, idempotency_key, "replayed", 200, now, request_id=existing.id))
    session.commit()
    return existing


def _attempt(
    office: Principal | None,
    idempotency_key: str | None,
    outcome: str,
    http_status: int,
    at: datetime,
    request_id: uuid.UUID | None = None,
    errors: list[FieldError] | None = None,
) -> SubmissionAttempt:
    return SubmissionAttempt(
        occurred_at=at,
        correlation_id=correlation_id_var.get() or "unknown",
        user_id=office.user_id if office else None,
        practice_id=office.practice_id if office else None,
        idempotency_key=idempotency_key,
        outcome=outcome,
        http_status=http_status,
        request_id=request_id,
        # Error codes/fields/messages only, never the submitted body: it's PHI and support
        # doesn't need it to explain a rejection.
        errors=[asdict(e) for e in errors or []],
    )


def _fingerprint(draft: SubmissionDraft) -> str:
    canonical = json.dumps(asdict(draft), sort_keys=True, default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()


def _find_by_idempotency_key(
    session: Session, practice_id: uuid.UUID, key: str
) -> PriorAuthRequest | None:
    return session.scalar(
        select(PriorAuthRequest).where(
            PriorAuthRequest.practice_id == practice_id,
            PriorAuthRequest.idempotency_key == key,
        )
    )


def _find_linked_member(session: Session, member_number: str, practice_id: uuid.UUID) -> Member | None:
    return session.scalar(
        select(Member)
        .join(PatientPracticeLink, PatientPracticeLink.member_id == Member.id)
        .where(
            Member.member_number == member_number.strip().upper(),
            PatientPracticeLink.practice_id == practice_id,
        )
    )


def _coverage_periods(session: Session, member_id: uuid.UUID) -> list[CoveragePeriod]:
    rows = session.scalars(select(Coverage).where(Coverage.member_id == member_id))
    return [CoveragePeriod(c.start_date, c.end_date) for c in rows]
