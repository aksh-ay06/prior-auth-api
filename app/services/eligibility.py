"""The member's coverage, as the submission and decision rules need it."""

import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.domain.submission_rules import CoveragePeriod
from app.models import Coverage


def coverage_periods(session: Session, member_id: uuid.UUID) -> list[CoveragePeriod]:
    coverages = session.scalars(select(Coverage).where(Coverage.member_id == member_id))
    return [CoveragePeriod(coverage.start_date, coverage.end_date) for coverage in coverages]
