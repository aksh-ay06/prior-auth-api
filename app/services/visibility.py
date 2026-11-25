"""Who can see which requests. Every read of a request goes through here.

Requests a caller may not see are reported as "not found" rather than "forbidden", so the
API never confirms that a request (and thus a patient's care) exists to someone outside it.

What each audience sees *within* a request is decided by its response schema in app/api/.
"""

import uuid
from dataclasses import dataclass

from sqlalchemy import Select, or_, select
from sqlalchemy.orm import Session, selectinload

from app.auth import Principal
from app.errors import NotFound
from app.models import PriorAuthRequest, RequestStatus, Role
from app.services.audit import AuditAction, AuditTrail
from app.services.conflicts import treats_member
from app.services.paging import Page

# Lists render the member and practice of every row. Loading them in one batched query each
# (instead of lazily, one query per row) keeps a page at a constant number of round trips.
WITH_DISPLAY_RELATIONS = (selectinload(PriorAuthRequest.member), selectinload(PriorAuthRequest.practice))


@dataclass(frozen=True)
class RequestFilter:
    status: RequestStatus | None = None
    practice_id: uuid.UUID | None = None
    assigned_reviewer_id: uuid.UUID | None = None


def visible_requests(principal: Principal) -> Select[tuple[PriorAuthRequest]]:
    query = select(PriorAuthRequest)
    match principal.role:
        case Role.ADMIN:
            return query
        case Role.MEMBER:
            return query.where(PriorAuthRequest.member_id == principal.member_id)
        case Role.PROVIDER_OFFICE:
            # "Offices see the requests they submitted": any request from their practice,
            # not only those submitted by the same staff user.
            return query.where(PriorAuthRequest.practice_id == principal.practice_id)
        case Role.REVIEWER:
            # Reviewers need to read the queue to pick work, plus their own cases.
            claimable = (PriorAuthRequest.status == RequestStatus.PENDING_REVIEW) & ~treats_member(
                principal.clinician_id, PriorAuthRequest.member_id
            )
            return query.where(
                or_(
                    claimable,
                    PriorAuthRequest.assigned_reviewer_id == principal.user_id,
                    PriorAuthRequest.decided_by_user_id == principal.user_id,
                )
            )
    raise AssertionError(f"unhandled role {principal.role}")


class RequestReader:
    def __init__(self, session: Session, audit: AuditTrail):
        self._session = session
        self._audit = audit

    def open(self, principal: Principal, request_id: uuid.UUID) -> PriorAuthRequest:
        """Read one request on the caller's behalf, and log that access in the audit trail
        (HIPAA expects us to be able to say who looked at a patient's information)."""
        pa_request = self._find(principal, request_id)
        self._audit.record(principal, AuditAction.VIEWED, pa_request.id)
        return pa_request

    def list(self, principal: Principal, request_filter: RequestFilter, page: Page) -> list[PriorAuthRequest]:
        query = _apply_filter(visible_requests(principal), request_filter)
        query = query.order_by(PriorAuthRequest.submitted_at.desc(), PriorAuthRequest.id).options(
            *WITH_DISPLAY_RELATIONS
        )
        return list(self._session.scalars(query.limit(page.limit).offset(page.offset)))

    def _find(self, principal: Principal, request_id: uuid.UUID) -> PriorAuthRequest:
        pa_request = self._session.scalar(
            visible_requests(principal).where(PriorAuthRequest.id == request_id)
        )
        if pa_request is None:
            raise NotFound("No prior authorization request with this ID.")
        return pa_request


def _apply_filter(query: Select, request_filter: RequestFilter) -> Select:
    if request_filter.status is not None:
        query = query.where(PriorAuthRequest.status == request_filter.status)
    if request_filter.practice_id is not None:
        query = query.where(PriorAuthRequest.practice_id == request_filter.practice_id)
    if request_filter.assigned_reviewer_id is not None:
        query = query.where(PriorAuthRequest.assigned_reviewer_id == request_filter.assigned_reviewer_id)
    return query
