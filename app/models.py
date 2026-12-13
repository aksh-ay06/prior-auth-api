"""ORM mappings. The schema itself (including CHECK constraints and triggers) is owned by
the Alembic migrations in migrations/versions; keep the two in sync."""

import uuid
from datetime import date, datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import DateTime, FetchedValue, ForeignKey
from sqlalchemy import Enum as SAEnum
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship
from sqlalchemy.types import UserDefinedType


class Base(DeclarativeBase):
    type_annotation_map = {
        dict[str, Any]: JSONB,
        list[Any]: JSONB,
        datetime: DateTime(timezone=True),
    }


def _text_enum(enum_cls: type[StrEnum]) -> SAEnum:
    """Store an enum as its plain text value. The allowed values are enforced by CHECK
    constraints in the migrations, which are easier to evolve than Postgres enum types."""
    return SAEnum(
        enum_cls,
        native_enum=False,
        create_constraint=False,
        length=32,
        values_callable=lambda members: [member.value for member in members],
    )


class Role(StrEnum):
    MEMBER = "member"
    PROVIDER_OFFICE = "provider_office"
    REVIEWER = "reviewer"
    ADMIN = "admin"


class RequestStatus(StrEnum):
    PENDING_REVIEW = "pending_review"  # in the queue, nobody has picked it up
    IN_REVIEW = "in_review"  # owned by exactly one reviewer
    APPROVED = "approved"  # every procedure approved
    DENIED = "denied"  # every procedure denied
    PARTIALLY_APPROVED = "partially_approved"

    @property
    def is_decided(self) -> bool:
        return self in DECIDED_STATUSES


DECIDED_STATUSES = frozenset({RequestStatus.APPROVED, RequestStatus.DENIED, RequestStatus.PARTIALLY_APPROVED})


class AttemptOutcome(StrEnum):
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    REPLAYED = "replayed"  # idempotent retry that returned an earlier request


class LineOutcome(StrEnum):
    APPROVED = "approved"
    DENIED = "denied"


class CodeSystem(StrEnum):
    CPT = "CPT"
    HCPCS = "HCPCS"


# --- Reference data (seeded; no management endpoints) -----------------------------------


class Practice(Base):
    __tablename__ = "practices"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    name: Mapped[str]
    npi: Mapped[str]
    # IANA zone. "Today" for date-of-service rules is the practice's local date.
    timezone: Mapped[str]


class Member(Base):
    __tablename__ = "members"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    member_number: Mapped[str]  # what's printed on the insurance card
    first_name: Mapped[str]
    last_name: Mapped[str]
    date_of_birth: Mapped[date]


class Coverage(Base):
    __tablename__ = "coverages"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    member_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("members.id"))
    plan_name: Mapped[str]
    start_date: Mapped[date]
    end_date: Mapped[date | None]  # inclusive; NULL = open-ended


class PatientPracticeLink(Base):
    __tablename__ = "patient_practice_links"

    member_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("members.id"), primary_key=True)
    practice_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("practices.id"), primary_key=True)


class Clinician(Base):
    __tablename__ = "clinicians"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    npi: Mapped[str]
    full_name: Mapped[str]


class ClinicianPractice(Base):
    __tablename__ = "clinician_practices"

    clinician_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("clinicians.id"), primary_key=True)
    practice_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("practices.id"), primary_key=True)


class User(Base):
    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    role: Mapped[Role] = mapped_column(_text_enum(Role))
    display_name: Mapped[str]
    member_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("members.id"))
    practice_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("practices.id"))
    # Set for reviewers who also see patients; drives the conflict-of-interest rule.
    clinician_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("clinicians.id"))


# --- Prior authorization ----------------------------------------------------------------


class PriorAuthRequest(Base):
    __tablename__ = "prior_auth_requests"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    member_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("members.id"))
    practice_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("practices.id"))
    submitted_by_user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    submitted_at: Mapped[datetime]
    diagnosis_code: Mapped[str]
    date_of_service: Mapped[date]
    clinical_note: Mapped[str | None]
    status: Mapped[RequestStatus] = mapped_column(_text_enum(RequestStatus))
    assigned_reviewer_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    assigned_at: Mapped[datetime | None]
    decided_by_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    decided_at: Mapped[datetime | None]
    idempotency_key: Mapped[str | None]
    payload_fingerprint: Mapped[str | None]
    # Bumped by every UPDATE (optimistic concurrency); clients see it as the ETag.
    version: Mapped[int] = mapped_column()

    __mapper_args__ = {"version_id_col": version}

    service_lines: Mapped[list["ServiceLine"]] = relationship(
        back_populates="request", order_by="ServiceLine.line_number", lazy="selectin"
    )
    member: Mapped[Member] = relationship()
    practice: Mapped[Practice] = relationship()


class ServiceLine(Base):
    """One procedure on a request. Each line gets its own decision."""

    __tablename__ = "service_lines"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    request_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("prior_auth_requests.id"))
    line_number: Mapped[int]
    code: Mapped[str]
    code_system: Mapped[CodeSystem] = mapped_column(_text_enum(CodeSystem))
    units: Mapped[int]
    outcome: Mapped[LineOutcome | None] = mapped_column(_text_enum(LineOutcome))
    denial_reason: Mapped[str | None]
    decided_by_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    decided_at: Mapped[datetime | None]

    request: Mapped[PriorAuthRequest] = relationship(back_populates="service_lines")


class AuditEvent(Base):
    """Append-only. A trigger rejects UPDATE and DELETE."""

    __tablename__ = "audit_events"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    occurred_at: Mapped[datetime]
    actor_user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    actor_role: Mapped[str]
    action: Mapped[str]
    request_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("prior_auth_requests.id"))
    correlation_id: Mapped[str | None]
    details: Mapped[dict[str, Any]]


class SubmissionAttempt(Base):
    """Every POST to the submission endpoint, accepted or not. Lets support answer
    "my submission didn't go through" without asking the office to resend PHI."""

    __tablename__ = "submission_attempts"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    occurred_at: Mapped[datetime]
    correlation_id: Mapped[str]
    user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    practice_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("practices.id"))
    idempotency_key: Mapped[str | None]
    outcome: Mapped[AttemptOutcome] = mapped_column(_text_enum(AttemptOutcome))
    http_status: Mapped[int]
    request_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("prior_auth_requests.id"))
    errors: Mapped[list[Any]]


class TransactionId(UserDefinedType):
    """PostgreSQL xid8: the ID of the transaction that wrote the row. Read as a decimal string."""

    cache_ok = True

    def get_col_spec(self, **_) -> str:
        return "xid8"


class Notification(Base):
    """Outbox of events for provider offices (polled today; webhooks could drain it later).
    See migration 0002 for why rows carry the writing transaction's ID."""

    __tablename__ = "notifications"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    created_at: Mapped[datetime]
    practice_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("practices.id"))
    request_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("prior_auth_requests.id"))
    event_type: Mapped[str]
    payload: Mapped[dict[str, Any]]
    txid: Mapped[str] = mapped_column(TransactionId(), server_default=FetchedValue())
