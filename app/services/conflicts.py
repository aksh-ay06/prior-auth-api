"""Conflict of interest: "A reviewer must never review a request for a patient they treat."

We don't have a record of individual treatment relationships, only patient-practice links
and the practices a clinician works at. So we use the conservative reading: a reviewer is
conflicted if they work at ANY practice the patient is linked to (not only the submitting
practice). Reviewers without a clinician record (e.g. nurses) are never conflicted.
"""

import uuid

from sqlalchemy import ColumnElement, exists, false, select
from sqlalchemy.orm import Session

from app.errors import ReviewerConflictOfInterest
from app.models import ClinicianPractice, PatientPracticeLink, PriorAuthRequest


def treats_member(clinician_id: uuid.UUID | None, member_id) -> ColumnElement[bool]:
    """SQL condition: the clinician works at a practice the member is linked to.
    `member_id` may be a value or a column, so the same rule also filters queries."""
    if clinician_id is None:
        return false()
    return exists().where(
        PatientPracticeLink.member_id == member_id,
        PatientPracticeLink.practice_id == ClinicianPractice.practice_id,
        ClinicianPractice.clinician_id == clinician_id,
    )


def ensure_reviewer_may_review(
    session: Session, reviewer_clinician_id: uuid.UUID | None, pa_request: PriorAuthRequest
) -> None:
    if session.scalar(select(treats_member(reviewer_clinician_id, pa_request.member_id))):
        raise ReviewerConflictOfInterest(
            "This reviewer treats the patient on this request (they work at a practice the "
            "patient is linked to) and must not review it."
        )
