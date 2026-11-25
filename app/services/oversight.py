"""Read models for operations admins: support lookups and team workload."""

import uuid
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import AttemptOutcome, PriorAuthRequest, RequestStatus, Role, SubmissionAttempt, User
from app.services.paging import Page


@dataclass(frozen=True)
class AttemptFilter:
    correlation_id: str | None = None
    practice_id: uuid.UUID | None = None
    outcome: AttemptOutcome | None = None
    since: datetime | None = None


@dataclass(frozen=True)
class ReviewerWorkload:
    reviewer_user_id: uuid.UUID
    display_name: str
    open_requests: int
    oldest_assigned_at: datetime | None


class Oversight:
    def __init__(self, session: Session):
        self._session = session

    def submission_attempts(self, attempt_filter: AttemptFilter, page: Page) -> list[SubmissionAttempt]:
        query = select(SubmissionAttempt)
        if attempt_filter.correlation_id:
            query = query.where(SubmissionAttempt.correlation_id == attempt_filter.correlation_id)
        if attempt_filter.practice_id:
            query = query.where(SubmissionAttempt.practice_id == attempt_filter.practice_id)
        if attempt_filter.outcome:
            query = query.where(SubmissionAttempt.outcome == attempt_filter.outcome)
        if attempt_filter.since:
            query = query.where(SubmissionAttempt.occurred_at >= attempt_filter.since)
        query = query.order_by(SubmissionAttempt.id.desc()).limit(page.limit).offset(page.offset)
        return list(self._session.scalars(query))

    def reviewer_workload(self) -> list[ReviewerWorkload]:
        """Every reviewer, including those with nothing open, busiest first."""
        open_work = (
            select(
                PriorAuthRequest.assigned_reviewer_id.label("reviewer_id"),
                func.count().label("open_requests"),
                func.min(PriorAuthRequest.assigned_at).label("oldest_assigned_at"),
            )
            .where(PriorAuthRequest.status == RequestStatus.IN_REVIEW)
            .group_by(PriorAuthRequest.assigned_reviewer_id)
            .subquery()
        )
        open_requests = func.coalesce(open_work.c.open_requests, 0)
        rows = self._session.execute(
            select(User.id, User.display_name, open_requests, open_work.c.oldest_assigned_at)
            .outerjoin(open_work, open_work.c.reviewer_id == User.id)
            .where(User.role == Role.REVIEWER)
            .order_by(open_requests.desc(), User.display_name)
        )
        return [ReviewerWorkload(*row) for row in rows]
