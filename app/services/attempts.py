"""Log of every call to the submission endpoint, for the support desk.

When an office says "my submission didn't go through", support looks it up here by
practice, time or correlation ID. Only the errors we returned are stored, never the
submitted body: it's PHI, and support doesn't need it to explain a rejection.
"""

import logging
import uuid
from dataclasses import asdict, dataclass

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app.auth import Principal
from app.clock import Clock
from app.errors import FieldError
from app.models import AttemptOutcome, SubmissionAttempt
from app.request_context import correlation_id_var

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SubmissionContext:
    """Who is submitting, and under which idempotency key (if any)."""

    office: Principal
    idempotency_key: str | None = None


class AttemptLog:
    def __init__(self, session_factory: sessionmaker[Session], clock: Clock):
        self._session_factory = session_factory
        self._clock = clock

    def stage_accepted(self, session: Session, context: SubmissionContext, request_id: uuid.UUID) -> None:
        """Add to the caller's transaction, so it commits with the new request."""
        session.add(self._attempt(context, AttemptOutcome.ACCEPTED, 201, request_id=request_id))

    def stage_replayed(self, session: Session, context: SubmissionContext, request_id: uuid.UUID) -> None:
        session.add(self._attempt(context, AttemptOutcome.REPLAYED, 200, request_id=request_id))

    def record_rejection(
        self, context: SubmissionContext, http_status: int, errors: list[FieldError]
    ) -> None:
        """Save in its own transaction: the caller's is about to be rolled back.

        Best effort: if this write fails (e.g. the database is struggling), the office must
        still get the real rejection, not a 500 caused by our bookkeeping. The failure is
        logged with the correlation ID so the gap in the support log is itself traceable."""
        try:
            with self._session_factory.begin() as session:
                session.add(self._attempt(context, AttemptOutcome.REJECTED, http_status, errors=errors))
        except SQLAlchemyError:
            logger.exception("could not record rejected submission attempt")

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
