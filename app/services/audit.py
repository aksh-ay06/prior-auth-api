"""Audit trail writer.

Callers add the audit event to the *same* session/transaction as the change it describes,
so a change can't be committed without its audit record (or vice versa)."""

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy.orm import Session

from app.auth import Principal
from app.models import AuditEvent
from app.request_context import correlation_id_var


class AuditAction(StrEnum):
    SUBMITTED = "request.submitted"
    VIEWED = "request.viewed"
    CLAIMED = "request.claimed"
    REASSIGNED = "request.reassigned"
    RETURNED_TO_QUEUE = "request.returned_to_queue"
    DECIDED = "request.decided"


def record(
    session: Session,
    actor: Principal,
    action: AuditAction,
    at: datetime,
    request_id: uuid.UUID | None = None,
    details: dict[str, Any] | None = None,
) -> None:
    session.add(
        AuditEvent(
            occurred_at=at,
            actor_user_id=actor.user_id,
            actor_role=actor.role.value,
            action=action.value,
            request_id=request_id,
            correlation_id=correlation_id_var.get(),
            details=details or {},
        )
    )
