"""Who can see which requests. Every read goes through here.

Requests a caller may not see are reported as "not found" rather than "forbidden", so the
API never confirms that a request (and thus a patient's care) exists to someone outside it.

What each audience sees *within* a request is decided by its response schema in app/api/.
"""

import uuid
from datetime import datetime

from sqlalchemy import Select, or_, select
from sqlalchemy.orm import Session

from app.auth import Principal
from app.errors import NotFound
from app.models import PriorAuthRequest, RequestStatus, Role
from app.services import audit
from app.services.audit import AuditAction
from app.services.review import treats_member_clause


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
            in_queue = PriorAuthRequest.status == RequestStatus.PENDING_REVIEW
            conflict = treats_member_clause(principal.clinician_id, PriorAuthRequest.member_id)
            if conflict is not None:
                in_queue = in_queue & ~conflict
            return query.where(
                or_(
                    in_queue,
                    PriorAuthRequest.assigned_reviewer_id == principal.user_id,
                    PriorAuthRequest.decided_by_user_id == principal.user_id,
                )
            )
    raise AssertionError(f"unhandled role {principal.role}")


def get_visible_request(
    session: Session, principal: Principal, request_id: uuid.UUID, now: datetime
) -> PriorAuthRequest:
    """Fetch one request the caller may see, and record the access in the audit trail
    (HIPAA expects us to be able to say who looked at a patient's information)."""
    request = session.scalar(visible_requests(principal).where(PriorAuthRequest.id == request_id))
    if request is None:
        raise NotFound("No prior authorization request with this ID.")
    audit.record(session, principal, AuditAction.VIEWED, now, request_id=request.id)
    session.commit()
    return request


def list_visible_requests(
    session: Session,
    principal: Principal,
    *,
    status: RequestStatus | None = None,
    limit: int = 50,
    offset: int = 0,
    extra_filters: tuple = (),
) -> list[PriorAuthRequest]:
    query = visible_requests(principal).where(*extra_filters)
    if status is not None:
        query = query.where(PriorAuthRequest.status == status)
    query = query.order_by(PriorAuthRequest.submitted_at.desc(), PriorAuthRequest.id)
    return list(session.scalars(query.limit(limit).offset(offset)))
