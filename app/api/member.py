"""API for members (patients).

Members see their requests and the outcome of each procedure. Clinical notes, diagnosis,
denial reasons and anything about reviewers are internal, so this module's response
schemas simply don't have those fields: they can't leak through a serialization mistake.
"""

import uuid
from datetime import date, datetime
from enum import StrEnum
from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from app.api.common import STANDARD_ERRORS, error_responses
from app.api.dependencies import Paging, Reader
from app.auth import Principal, require_role
from app.db import DbSession
from app.models import PriorAuthRequest, Role, ServiceLine
from app.services.visibility import RequestFilter

router = APIRouter(prefix="/v1/member", tags=["Members"], responses=STANDARD_ERRORS)
MemberUser = Annotated[Principal, Depends(require_role(Role.MEMBER))]


class MemberRequestStatus(StrEnum):
    """Members don't need our internal workflow states (queued vs. in review)."""

    PENDING = "pending"
    APPROVED = "approved"
    DENIED = "denied"
    PARTIALLY_APPROVED = "partially_approved"


class MemberProcedureStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    DENIED = "denied"


class MemberProcedureOut(BaseModel):
    code: str
    units: int
    status: MemberProcedureStatus

    @classmethod
    def of(cls, line: ServiceLine) -> "MemberProcedureOut":
        status = MemberProcedureStatus(line.outcome.value) if line.outcome else MemberProcedureStatus.PENDING
        return cls(code=line.code, units=line.units, status=status)


class MemberRequestOut(BaseModel):
    id: uuid.UUID
    status: MemberRequestStatus
    practice_name: str
    date_of_service: date
    submitted_at: datetime
    decided_at: datetime | None
    procedures: list[MemberProcedureOut]

    @classmethod
    def of(cls, pa_request: PriorAuthRequest) -> "MemberRequestOut":
        status = (
            MemberRequestStatus(pa_request.status.value)
            if pa_request.status.is_decided
            else MemberRequestStatus.PENDING
        )
        return cls(
            id=pa_request.id,
            status=status,
            practice_name=pa_request.practice.name,
            date_of_service=pa_request.date_of_service,
            submitted_at=pa_request.submitted_at,
            decided_at=pa_request.decided_at,
            procedures=[MemberProcedureOut.of(line) for line in pa_request.service_lines],
        )


@router.get("/prior-auth-requests", response_model=list[MemberRequestOut], summary="List my requests")
def list_my_requests(
    member: MemberUser, session: DbSession, reader: Reader, page: Paging
) -> list[MemberRequestOut]:
    with session.begin():
        return [MemberRequestOut.of(pa_request) for pa_request in reader.list(member, RequestFilter(), page)]


@router.get(
    "/prior-auth-requests/{request_id}",
    response_model=MemberRequestOut,
    summary="Get one of my requests",
    responses=error_responses(404),
)
def get_my_request(
    request_id: uuid.UUID, member: MemberUser, session: DbSession, reader: Reader
) -> MemberRequestOut:
    with session.begin():  # commits the audit record of this view
        return MemberRequestOut.of(reader.open(member, request_id))
