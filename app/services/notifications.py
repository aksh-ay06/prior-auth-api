"""Outbox of events for provider offices.

Rows are staged in the same transaction as the event they announce. Offices poll them
today; a webhook sender could drain the same table later without touching the producers."""

import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.clock import Clock
from app.models import Notification, PriorAuthRequest

REQUEST_DECIDED = "request.decided"


class NotificationOutbox:
    def __init__(self, session: Session, clock: Clock):
        self._session = session
        self._clock = clock

    def announce_decision(self, pa_request: PriorAuthRequest) -> None:
        self._session.add(
            Notification(
                created_at=self._clock.now(),
                practice_id=pa_request.practice_id,
                request_id=pa_request.id,
                event_type=REQUEST_DECIDED,
                payload={"request_id": str(pa_request.id), "status": pa_request.status.value},
            )
        )

    def for_practice(self, practice_id: uuid.UUID, after_id: int, limit: int) -> list[Notification]:
        return list(
            self._session.scalars(
                select(Notification)
                .where(Notification.practice_id == practice_id, Notification.id > after_id)
                .order_by(Notification.id)
                .limit(limit)
            )
        )
