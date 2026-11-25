"""Audit trail: who did what to which request, and when.

Events are staged in the caller's session, so they commit in the same transaction as the
change they describe: a change can't be saved without its audit record, or vice versa."""

import uuid
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth import Principal
from app.clock import Clock
from app.models import AuditEvent, User
from app.request_context import correlation_id_var


class AuditAction(StrEnum):
    SUBMITTED = "request.submitted"
    VIEWED = "request.viewed"
    CLAIMED = "request.claimed"
    REASSIGNED = "request.reassigned"
    RETURNED_TO_QUEUE = "request.returned_to_queue"
    DECIDED = "request.decided"


@dataclass(frozen=True)
class AuditEntry:
    event: AuditEvent
    actor_display_name: str


class AuditTrail:
    def __init__(self, session: Session, clock: Clock):
        self._session = session
        self._clock = clock

    def record(
        self,
        actor: Principal,
        action: AuditAction,
        request_id: uuid.UUID,
        details: dict[str, Any] | None = None,
    ) -> None:
        self._session.add(
            AuditEvent(
                occurred_at=self._clock.now(),
                actor_user_id=actor.user_id,
                actor_role=actor.role.value,
                action=action.value,
                request_id=request_id,
                correlation_id=correlation_id_var.get(),
                details=details or {},
            )
        )

    def entries_for(self, request_id: uuid.UUID) -> list[AuditEntry]:
        self._session.flush()  # include events staged earlier in this same transaction
        rows = self._session.execute(
            select(AuditEvent, User.display_name)
            .join(User, User.id == AuditEvent.actor_user_id)
            .where(AuditEvent.request_id == request_id)
            .order_by(AuditEvent.id)
        )
        return [AuditEntry(event, name) for event, name in rows]
