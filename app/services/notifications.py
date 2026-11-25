"""Outbox of events for provider offices.

Rows are staged in the same transaction as the event they announce, so an event exists if and
only if the change it describes committed. Offices poll with a cursor today; a webhook sender
could drain the same table later without touching the producers.
"""

import base64
import binascii
import uuid
from dataclasses import dataclass

from sqlalchemy import cast, func, literal, select, tuple_
from sqlalchemy.orm import Session

from app.clock import Clock
from app.errors import FieldError, ValidationFailed
from app.models import Notification, PriorAuthRequest, TransactionId

REQUEST_DECIDED = "request.decided"


@dataclass(frozen=True)
class NotificationCursor:
    """Position in a practice's event stream, in commit order: (writing transaction, id).
    Opaque to clients; see migration 0002 for why plain ids are not safe."""

    txid: int = 0
    id: int = 0

    def encode(self) -> str:
        return base64.urlsafe_b64encode(f"{self.txid}:{self.id}".encode()).decode()

    @classmethod
    def decode(cls, token: str | None) -> "NotificationCursor":
        if not token:
            return cls()
        try:
            txid, _, row_id = base64.urlsafe_b64decode(token.encode()).decode().partition(":")
            return cls(int(txid), int(row_id))
        except (ValueError, binascii.Error, UnicodeDecodeError) as exc:
            message = "Not a cursor returned by this API. Omit it to start from the beginning."
            raise ValidationFailed([FieldError("cursor", "invalid_cursor", message)]) from exc


@dataclass(frozen=True)
class NotificationPage:
    notifications: list[Notification]
    next_cursor: NotificationCursor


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

    def after(self, practice_id: uuid.UUID, cursor: NotificationCursor, limit: int) -> NotificationPage:
        """Events after `cursor`, oldest first. Only events from transactions older than the
        oldest still-running transaction are returned, so an event committing later can never
        land behind a cursor a client already holds. (A long-running transaction delays
        delivery; it can't cause a loss.)"""
        commit_horizon = func.pg_snapshot_xmin(func.pg_current_snapshot())
        position = tuple_(Notification.txid, Notification.id)
        after_cursor = tuple_(cast(literal(str(cursor.txid)), TransactionId()), literal(cursor.id))
        rows = list(
            self._session.scalars(
                select(Notification)
                .where(
                    Notification.practice_id == practice_id,
                    Notification.txid < commit_horizon,
                    position > after_cursor,
                )
                .order_by(Notification.txid, Notification.id)
                .limit(limit)
            )
        )
        next_cursor = NotificationCursor(int(rows[-1].txid), rows[-1].id) if rows else cursor
        return NotificationPage(rows, next_cursor)
