"""API for operations admins: oversight, reassignment, audit, and support tooling."""

import re
import uuid
from datetime import date, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Response
from pydantic import BaseModel, Field

from app.api.common import STANDARD_ERRORS, InputModel, OutputModel, SingleLineText, error_responses
from app.api.dependencies import Audit, OversightReports, Paging, Reader, Reviews
from app.auth import Principal, require_role
from app.db import DbSession
from app.errors import FieldError, PreconditionRequired, ValidationFailed
from app.models import AttemptOutcome, LineOutcome, PriorAuthRequest, RequestStatus, Role
from app.services.audit import AuditEntry
from app.services.oversight import AttemptFilter
from app.services.visibility import RequestFilter

router = APIRouter(prefix="/v1/admin", tags=["Operations admins"], responses=STANDARD_ERRORS)
AdminUser = Annotated[Principal, Depends(require_role(Role.ADMIN))]


class AdminServiceLineOut(OutputModel):
    id: uuid.UUID
    code: str
    code_system: str
    units: int
    outcome: LineOutcome | None
    denial_reason: str | None
    decided_by_user_id: uuid.UUID | None
    decided_at: datetime | None


class AdminRequestOut(BaseModel):
    id: uuid.UUID
    version: int = Field(
        description="Changes whenever the request does. Send it back as `If-Match` when "
        "reassigning, so a change made since you loaded the request isn't overwritten."
    )
    status: RequestStatus
    member_number: str
    practice_id: uuid.UUID
    practice_name: str
    submitted_by_user_id: uuid.UUID
    submitted_at: datetime
    diagnosis_code: str
    date_of_service: date
    clinical_note: str | None
    assigned_reviewer_user_id: uuid.UUID | None
    assigned_at: datetime | None
    decided_by_user_id: uuid.UUID | None
    decided_at: datetime | None
    service_lines: list[AdminServiceLineOut]

    @classmethod
    def of(cls, pa_request: PriorAuthRequest) -> "AdminRequestOut":
        return cls(
            id=pa_request.id,
            version=pa_request.version,
            status=pa_request.status,
            member_number=pa_request.member.member_number,
            practice_id=pa_request.practice_id,
            practice_name=pa_request.practice.name,
            submitted_by_user_id=pa_request.submitted_by_user_id,
            submitted_at=pa_request.submitted_at,
            diagnosis_code=pa_request.diagnosis_code,
            date_of_service=pa_request.date_of_service,
            clinical_note=pa_request.clinical_note,
            assigned_reviewer_user_id=pa_request.assigned_reviewer_id,
            assigned_at=pa_request.assigned_at,
            decided_by_user_id=pa_request.decided_by_user_id,
            decided_at=pa_request.decided_at,
            service_lines=[AdminServiceLineOut.model_validate(line) for line in pa_request.service_lines],
        )


def etag(version: int) -> str:
    return f'"{version}"'


_IF_MATCH = re.compile(r'^(?:W/)?"?(\d{1,9})"?$')


def seen_version(if_match: str | None) -> int:
    """The version the admin last saw, from If-Match. Required: a reassignment based on an
    unknown view of the request can't be checked against changes made in the meantime."""
    if if_match is None:
        raise PreconditionRequired(
            "Send the request's current ETag (from GET, or the `version` field) in the If-Match "
            "header, so we can tell whether it changed since you loaded it."
        )
    match = _IF_MATCH.match(if_match.strip())
    if match is None:
        message = 'Must be the ETag returned for this request, e.g. "3".'
        raise ValidationFailed([FieldError("If-Match", "invalid_if_match", message)])
    return int(match.group(1))


class AuditEventOut(BaseModel):
    id: int
    occurred_at: datetime
    actor_user_id: uuid.UUID
    actor_display_name: str
    actor_role: str
    action: str
    correlation_id: str | None
    details: dict[str, Any]

    @classmethod
    def of(cls, entry: AuditEntry) -> "AuditEventOut":
        event = entry.event
        return cls(
            id=event.id,
            occurred_at=event.occurred_at,
            actor_user_id=event.actor_user_id,
            actor_display_name=entry.actor_display_name,
            actor_role=event.actor_role,
            action=event.action,
            correlation_id=event.correlation_id,
            details=event.details,
        )


class AssignmentIn(InputModel):
    reviewer_user_id: uuid.UUID | None = Field(
        description="Reviewer to hand the request to, or null to put it back in the queue."
    )


class SubmissionAttemptOut(OutputModel):
    id: int
    occurred_at: datetime
    correlation_id: str
    user_id: uuid.UUID | None
    practice_id: uuid.UUID | None
    idempotency_key: str | None
    outcome: AttemptOutcome
    http_status: int
    request_id: uuid.UUID | None
    errors: list[dict[str, Any]]


class ReviewerWorkloadOut(OutputModel):
    reviewer_user_id: uuid.UUID
    display_name: str
    open_requests: int
    oldest_assigned_at: datetime | None


@router.get("/prior-auth-requests", response_model=list[AdminRequestOut], summary="Search all requests")
def list_requests(
    admin: AdminUser,
    session: DbSession,
    reader: Reader,
    page: Paging,
    status: RequestStatus | None = None,
    practice_id: uuid.UUID | None = None,
    reviewer_user_id: uuid.UUID | None = None,
) -> list[AdminRequestOut]:
    request_filter = RequestFilter(
        status=status, practice_id=practice_id, assigned_reviewer_id=reviewer_user_id
    )
    with session.begin():
        return [AdminRequestOut.of(pa_request) for pa_request in reader.list(admin, request_filter, page)]


@router.get(
    "/prior-auth-requests/{request_id}",
    response_model=AdminRequestOut,
    summary="Get any request",
    responses=error_responses(404),
)
def get_request(
    request_id: uuid.UUID, admin: AdminUser, session: DbSession, reader: Reader, response: Response
) -> AdminRequestOut:
    with session.begin():  # commits the audit record of this view
        out = AdminRequestOut.of(reader.open(admin, request_id))
    response.headers["ETag"] = etag(out.version)
    return out


@router.get(
    "/prior-auth-requests/{request_id}/audit-trail",
    response_model=list[AuditEventOut],
    summary="Every step taken on a request: who did what, and when",
    responses=error_responses(404),
)
def audit_trail(
    request_id: uuid.UUID, admin: AdminUser, session: DbSession, reader: Reader, audit: Audit
) -> list[AuditEventOut]:
    """Reading the trail is itself an access to the request, so it is logged as a view."""
    with session.begin():
        pa_request = reader.open(admin, request_id)
        return [AuditEventOut.of(entry) for entry in audit.entries_for(pa_request.id)]


@router.put(
    "/prior-auth-requests/{request_id}/assignment",
    response_model=AdminRequestOut,
    summary="Reassign a request, or return it to the queue",
    responses={
        **error_responses(404, 409, 422),
        412: {"description": "The request changed since you loaded it (`stale_version`). Reload and retry."},
        428: {"description": "`If-Match` is missing (`precondition_required`)."},
    },
)
def reassign(
    request_id: uuid.UUID,
    body: AssignmentIn,
    admin: AdminUser,
    session: DbSession,
    reviews: Reviews,
    response: Response,
    if_match: Annotated[
        SingleLineText | None,
        Header(alias="If-Match", description="The request's ETag (its `version`) when you loaded it."),
    ] = None,
) -> AdminRequestOut:
    version = seen_version(if_match)
    with session.begin():
        if body.reviewer_user_id is None:
            pa_request = reviews.return_to_queue(admin, request_id, version)
        else:
            pa_request = reviews.reassign(admin, request_id, body.reviewer_user_id, version)
        out = AdminRequestOut.of(pa_request)
    response.headers["ETag"] = etag(out.version)
    return out


@router.get(
    "/submission-attempts",
    response_model=list[SubmissionAttemptOut],
    summary="Support: find what happened to a submission",
)
def submission_attempts(
    admin: AdminUser,
    session: DbSession,
    oversight: OversightReports,
    page: Paging,
    correlation_id: SingleLineText | None = None,
    practice_id: uuid.UUID | None = None,
    outcome: AttemptOutcome | None = None,
    since: datetime | None = None,
) -> list[SubmissionAttemptOut]:
    """Every call to the submission endpoint is recorded, accepted or not, with the errors we
    returned (never the submitted clinical content). Search by the office's practice and
    time window, or by the `X-Correlation-ID` the office received."""
    attempt_filter = AttemptFilter(
        correlation_id=correlation_id, practice_id=practice_id, outcome=outcome, since=since
    )
    with session.begin():
        attempts = oversight.submission_attempts(attempt_filter, page)
        return [SubmissionAttemptOut.model_validate(attempt) for attempt in attempts]


@router.get(
    "/reviewer-workload", response_model=list[ReviewerWorkloadOut], summary="Open requests per reviewer"
)
def reviewer_workload(
    admin: AdminUser, session: DbSession, oversight: OversightReports
) -> list[ReviewerWorkloadOut]:
    """Every reviewer, including those with nothing open, busiest first."""
    with session.begin():
        return [ReviewerWorkloadOut.model_validate(workload) for workload in oversight.reviewer_workload()]
