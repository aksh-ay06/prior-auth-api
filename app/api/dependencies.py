"""Wiring: builds each service from the per-request session and clock.

Endpoints depend on these instead of assembling services themselves, so a service's
collaborators can change without touching any route. Services only stage changes in the
shared session; the endpoint decides where the transaction begins and commits."""

from typing import Annotated

from fastapi import Depends, Query

from app.clock import Clock, get_clock
from app.db import DbSession
from app.services.attempts import AttemptLog
from app.services.audit import AuditTrail
from app.services.notifications import NotificationOutbox
from app.services.oversight import Oversight
from app.services.paging import Page
from app.services.review import ReviewService
from app.services.submissions import SubmissionService
from app.services.visibility import RequestReader

AppClock = Annotated[Clock, Depends(get_clock)]


def get_audit_trail(session: DbSession, clock: AppClock) -> AuditTrail:
    return AuditTrail(session, clock)


Audit = Annotated[AuditTrail, Depends(get_audit_trail)]


def get_attempt_log(session: DbSession, clock: AppClock) -> AttemptLog:
    return AttemptLog(session, clock)


Attempts = Annotated[AttemptLog, Depends(get_attempt_log)]


def get_submission_service(
    session: DbSession,
    clock: AppClock,
    audit: Audit,
    attempts: Attempts,
) -> SubmissionService:
    return SubmissionService(session, clock, audit, attempts)


def get_outbox(session: DbSession, clock: AppClock) -> NotificationOutbox:
    return NotificationOutbox(session, clock)


def get_review_service(
    session: DbSession,
    clock: AppClock,
    audit: Audit,
    outbox: Annotated[NotificationOutbox, Depends(get_outbox)],
) -> ReviewService:
    return ReviewService(session, clock, audit, outbox)


def get_request_reader(session: DbSession, audit: Audit) -> RequestReader:
    return RequestReader(session, audit)


def get_oversight(session: DbSession) -> Oversight:
    return Oversight(session)


def get_page(
    limit: Annotated[int, Query(ge=1, le=100, description="Page size (max 100).")] = 50,
    offset: Annotated[int, Query(ge=0, description="Number of results to skip.")] = 0,
) -> Page:
    return Page(limit=limit, offset=offset)


Submissions = Annotated[SubmissionService, Depends(get_submission_service)]
Reviews = Annotated[ReviewService, Depends(get_review_service)]
Reader = Annotated[RequestReader, Depends(get_request_reader)]
Outbox = Annotated[NotificationOutbox, Depends(get_outbox)]
OversightReports = Annotated[Oversight, Depends(get_oversight)]
Paging = Annotated[Page, Depends(get_page)]
