"""Pure unit tests for the submission rules (no database)."""

import uuid
from datetime import date

import pytest

from app.domain.codes import normalize_icd10, procedure_code_system
from app.domain.submission_rules import (
    CoveragePeriod,
    LineDraft,
    MemberFacts,
    SubmissionDraft,
    check_submission,
    latest_allowed_date_of_service,
)
from app.errors import ValidationFailed
from app.models import CodeSystem

TODAY = date(2026, 6, 15)
COVERED = MemberFacts(
    member_id=uuid.uuid4(), coverages=[CoveragePeriod(date(2026, 1, 1), date(2026, 12, 31))]
)


def draft(**overrides) -> SubmissionDraft:
    base = dict(
        member_number="M1",
        diagnosis_code="M17.11",
        date_of_service=date(2026, 7, 1),
        service_lines=[LineDraft("27447", 1)],
    )
    return SubmissionDraft(**(base | overrides))


def rejection_codes(submission: SubmissionDraft, member: MemberFacts = COVERED) -> list[str]:
    try:
        check_submission(submission, TODAY, member)
    except ValidationFailed as rejection:
        return [error.code for error in rejection.details]
    return []


def units_codes(units: int, confirm: bool = False) -> list[str]:
    return rejection_codes(draft(service_lines=[LineDraft("27447", units, confirm)]))


def test_cpt_and_hcpcs_formats_are_recognized():
    assert procedure_code_system("27447") == CodeSystem.CPT
    assert procedure_code_system("0042T") == CodeSystem.CPT
    assert procedure_code_system("E0601") == CodeSystem.HCPCS


@pytest.mark.parametrize("code", ["2744", "274477", "W1234", "E06O1", ""])
def test_malformed_procedure_codes_are_rejected(code):
    assert procedure_code_system(code) is None


@pytest.mark.parametrize(("raw", "normalized"), [("m1711", "M17.11"), ("E11.9", "E11.9"), ("I10", "I10")])
def test_icd10_codes_are_normalized_to_dotted_form(raw, normalized):
    assert normalize_icd10(raw) == normalized


@pytest.mark.parametrize("code", ["U07", "1M7.11", "M17.12345", "M1"])
def test_malformed_icd10_codes_are_rejected(code):
    assert normalize_icd10(code) is None


def test_valid_draft_is_accepted_in_canonical_form():
    accepted = check_submission(draft(diagnosis_code="m1711"), TODAY, COVERED)
    assert accepted.member_id == COVERED.member_id
    assert accepted.diagnosis_code == "M17.11"
    assert [(line.code, line.code_system) for line in accepted.lines] == [("27447", CodeSystem.CPT)]


def test_coverage_must_include_the_date_of_service():
    assert rejection_codes(draft(date_of_service=date(2027, 1, 1))) == ["no_active_coverage"]


def test_coverage_end_date_is_inclusive():
    assert rejection_codes(draft(date_of_service=date(2026, 12, 31))) == []


def test_unlinked_member_gets_no_coverage_error():
    unlinked = MemberFacts(member_id=None, coverages=[])
    assert rejection_codes(draft(), unlinked) == ["member_not_linked_to_practice"]


def test_one_year_window_maps_leap_day_to_february_28():
    assert latest_allowed_date_of_service(date(2028, 2, 29)) == date(2029, 2, 28)


def test_one_year_window_is_the_same_calendar_day_next_year():
    assert latest_allowed_date_of_service(date(2026, 3, 1)) == date(2027, 3, 1)


def test_up_to_30_units_needs_no_confirmation():
    assert units_codes(30) == []


def test_more_than_30_units_needs_confirmation():
    assert units_codes(31) == ["units_require_confirmation"]
    assert units_codes(31, confirm=True) == []


def test_confirmation_cannot_exceed_the_absolute_maximum():
    assert units_codes(999, confirm=True) == []
    assert units_codes(1000, confirm=True) == ["units_too_high"]


def test_zero_units_is_rejected():
    assert units_codes(0) == ["units_too_low"]


def test_a_request_needs_at_least_one_procedure():
    assert rejection_codes(draft(service_lines=[])) == ["no_service_lines"]


def test_a_request_has_at_most_20_procedures():
    many = [LineDraft(f"{10000 + i}", 1) for i in range(21)]
    assert rejection_codes(draft(service_lines=many)) == ["too_many_service_lines"]
