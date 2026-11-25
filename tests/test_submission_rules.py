"""Pure unit tests for the submission rules (no database)."""

from datetime import date

from app.domain.codes import normalize_icd10, procedure_code_system
from app.domain.submission_rules import (
    CoveragePeriod,
    LineDraft,
    MemberFacts,
    SubmissionDraft,
    check_submission,
    latest_allowed_date_of_service,
)
from app.models import CodeSystem

TODAY = date(2026, 6, 15)
COVERED = MemberFacts(linked=True, coverages=[CoveragePeriod(date(2026, 1, 1), date(2026, 12, 31))])


def draft(**kw) -> SubmissionDraft:
    base = dict(
        member_number="M1",
        diagnosis_code="M17.11",
        date_of_service=date(2026, 7, 1),
        service_lines=[LineDraft("27447", 1)],
    )
    return SubmissionDraft(**(base | kw))


def codes(errors):
    return [e.code for e in errors]


def test_code_formats():
    assert procedure_code_system("27447") == CodeSystem.CPT
    assert procedure_code_system("0042T") == CodeSystem.CPT
    assert procedure_code_system("E0601") == CodeSystem.HCPCS
    for bad in ("2744", "274477", "W1234", "E06O1", ""):
        assert procedure_code_system(bad) is None
    assert normalize_icd10("m1711") == "M17.11"
    assert normalize_icd10("E11.9") == "E11.9"
    assert normalize_icd10("I10") == "I10"
    for bad in ("U07", "1M7.11", "M17.12345", "M1"):
        assert normalize_icd10(bad) is None


def test_coverage_must_include_the_date_of_service():
    _, errors = check_submission(draft(date_of_service=date(2027, 1, 1)), TODAY, COVERED)
    assert codes(errors) == ["no_active_coverage"]
    _, errors = check_submission(draft(date_of_service=date(2026, 12, 31)), TODAY, COVERED)
    assert errors == []


def test_one_year_window_handles_leap_day():
    assert latest_allowed_date_of_service(date(2028, 2, 29)) == date(2029, 2, 28)
    assert latest_allowed_date_of_service(date(2026, 3, 1)) == date(2027, 3, 1)


def test_units_thresholds():
    def units_errors(units, confirm=False):
        _, errors = check_submission(draft(service_lines=[LineDraft("27447", units, confirm)]), TODAY, COVERED)
        return codes(errors)

    assert units_errors(30) == []
    assert units_errors(31) == ["units_require_confirmation"]
    assert units_errors(31, confirm=True) == []
    assert units_errors(999, confirm=True) == []
    assert units_errors(1000, confirm=True) == ["units_too_high"]
    assert units_errors(0) == ["units_too_low"]


def test_line_count_limits():
    _, errors = check_submission(draft(service_lines=[]), TODAY, COVERED)
    assert codes(errors) == ["no_service_lines"]
    many = [LineDraft(f"{10000 + i}", 1) for i in range(21)]
    _, errors = check_submission(draft(service_lines=many), TODAY, COVERED)
    assert codes(errors) == ["too_many_service_lines"]
