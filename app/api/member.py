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
from sqlalchemy.orm import Session

from app.api.common import STANDARD_ERRORS, Limit, Offset, error_responses
from app.auth import Principal, require_role
from app.clock import Clock, get_clock
from app.db import get_session
from app.models import PriorAuthRequest, Role
from app.services import visibility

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


class MemberRequestOut(BaseModel):
    id: uuid.UUID
    status: MemberRequestStatus
    practice_name: str
    date_of_service: date
    submitted_at: datetime
    decided_at: datetime | None
    procedures: list[MemberProcedureOut]

    @classmethod
    def of(cls, r: PriorAuthRequest) -> "MemberRequestOut":
        status = (
            MemberRequestStatus(r.status.value) if r.status.is_decided else MemberRequestStatus.PENDING
        )
        return cls(
            id=r.id,
            status=status,
            practice_name=r.practice.name,
            date_of_service=r.date_of_service,
            submitted_at=r.submitted_at,
            decided_at=r.decided_at,
            procedures=[
                MemberProcedureOut(
                    code=l.code,
                    units=l.units,
                    status=MemberProcedureStatus(l.outcome.value) if l.outcome else MemberProcedureStatus.PENDING,
                )
                for l in r.service_lines
            ],
        )


@router.get("/prior-auth-requests", response_model=list[MemberRequestOut], summary="List my requests")
def list_my_requests(
    member: MemberUser,
    session: Session = Depends(get_session),
    limit: Limit = 50,
    offset: Offset = 0,
) -> list[MemberRequestOut]:
    rows = visibility.list_visible_requests(session, member, limit=limit, offset=offset)
    return [MemberRequestOut.of(r) for r in rows]


@router.get(
    "/prior-auth-requests/{request_id}",
    response_model=MemberRequestOut,
    summary="Get one of my requests",
    responses=error_responses(404),
)
def get_my_request(
    request_id: uuid.UUID,
    member: MemberUser,
    session: Session = Depends(get_session),
    clock: Clock = Depends(get_clock),
) -> MemberRequestOut:
    return MemberRequestOut.of(visibility.get_visible_request(session, member, request_id, clock.now()))

