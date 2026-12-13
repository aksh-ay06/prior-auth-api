"""Log of every call to the submission endpoint, for the support desk.

When an office says "my submission didn't go through", support looks it up here by
practice, time or correlation ID. Only the errors we returned are stored, never the
submitted body: it's PHI, and support doesn't need it to explain a rejection.
"""

import uuid
from dataclasses import asdict, dataclass

from sqlalchemy.orm import Session

from app.auth import Principal
from app.clock import Clock
from app.errors import FieldError
from app.models import AttemptOutcome, SubmissionAttempt
from app.request_context import correlation_id_var


@dataclass(frozen=True)
class SubmissionContext:
    """Who is submitting, and under which idempotency key (if any)."""

    office: Principal
    idempotency_key: str | None = None


class AttemptLog:
    """Stages attempt records in the caller's session; the caller's transaction commits them.

    Accepted and replayed attempts commit with the request they describe. A rejected attempt
    must be staged in a *new* transaction, after the rejected one was rolled back (see the
    submission endpoint)."""

    def __init__(self, session: Session, clock: Clock):
        self._session = session
        self._clock = clock

    def stage_accepted(self, context: SubmissionContext, request_id: uuid.UUID) -> None:
        self._session.add(self._attempt(context, AttemptOutcome.ACCEPTED, 201, request_id=request_id))

    def stage_replayed(self, context: SubmissionContext, request_id: uuid.UUID) -> None:
        self._session.add(self._attempt(context, AttemptOutcome.REPLAYED, 200, request_id=request_id))

    def stage_rejected(self, context: SubmissionContext, http_status: int, errors: list[FieldError]) -> None:
        self._session.add(self._attempt(context, AttemptOutcome.REJECTED, http_status, errors=errors))

    def _attempt(
        self,
        context: SubmissionContext,
        outcome: AttemptOutcome,
        http_status: int,
        *,
        request_id: uuid.UUID | None = None,
        errors: list[FieldError] | None = None,
    ) -> SubmissionAttempt:
        return SubmissionAttempt(
            occurred_at=self._clock.now(),
            correlation_id=correlation_id_var.get() or "unknown",
            user_id=context.office.user_id,
            practice_id=context.office.practice_id,
            idempotency_key=context.idempotency_key,
            outcome=outcome,
            http_status=http_status,
            request_id=request_id,
            errors=[asdict(error) for error in errors or []],
        )
