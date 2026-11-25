"""Business rules for accepting a prior authorization submission.

Every rule lives here, as plain code over plain data, so that when the UM team changes a
threshold or adds a rule there is exactly one place to edit and it's trivially unit-testable.

Rules collect *all* problems instead of stopping at the first one: offices told us they
can't tell why a submission was rejected, so we tell them everything to fix in one response.
"""

import uuid
from dataclasses import dataclass
from datetime import date

from app.domain.codes import normalize_icd10, normalize_procedure_code, procedure_code_system
from app.errors import FieldError, ValidationFailed
from app.models import CodeSystem

MAX_SERVICE_LINES = 20
TYPICAL_MAX_UNITS = 30  # above this is "almost always a typo" -> needs explicit confirmation
ABSOLUTE_MAX_UNITS = 999  # above this is never legitimate
MAX_YEARS_AHEAD = 1


@dataclass(frozen=True)
class LineDraft:
    code: str
    units: int
    confirm_high_units: bool = False


@dataclass(frozen=True)
class SubmissionDraft:
    member_number: str
    diagnosis_code: str
    date_of_service: date
    service_lines: list[LineDraft]
    clinical_note: str | None = None


@dataclass(frozen=True)
class CoveragePeriod:
    start_date: date
    end_date: date | None

    def covers(self, day: date) -> bool:
        return self.start_date <= day and (self.end_date is None or day <= self.end_date)


@dataclass(frozen=True)
class MemberFacts:
    """What the rules need to know about the member, as seen by the submitting practice.

    `member_id` is None both when the member doesn't exist and when they aren't linked to the
    practice, so a rejection never reveals whether someone is enrolled with us."""

    member_id: uuid.UUID | None
    coverages: list[CoveragePeriod]

    @property
    def linked(self) -> bool:
        return self.member_id is not None

    def covered_on(self, day: date) -> bool:
        return any(period.covers(day) for period in self.coverages)


@dataclass(frozen=True)
class NormalizedLine:
    code: str
    code_system: CodeSystem
    units: int


@dataclass(frozen=True)
class AcceptedSubmission:
    """A submission that passed every rule, in canonical form."""

    member_id: uuid.UUID
    diagnosis_code: str
    lines: list[NormalizedLine]


def latest_allowed_date_of_service(today: date) -> date:
    """Same calendar day MAX_YEARS_AHEAD years later (Feb 29 -> Feb 28)."""
    year = today.year + MAX_YEARS_AHEAD
    try:
        return today.replace(year=year)
    except ValueError:
        return today.replace(year=year, day=28)


def check_submission(draft: SubmissionDraft, today: date, member: MemberFacts) -> AcceptedSubmission:
    """Validate a draft against every rule. `today` is the submitting practice's local date.

    Raises ValidationFailed listing every problem found."""
    errors = [
        *_check_member(draft, member),
        *_check_diagnosis(draft.diagnosis_code),
        *_check_date_of_service(draft.date_of_service, today),
        *_check_coverage(draft.date_of_service, today, member),
        *_check_service_lines(draft.service_lines),
    ]
    if errors:
        raise ValidationFailed(errors)
    return AcceptedSubmission(
        member_id=member.member_id,
        diagnosis_code=normalize_icd10(draft.diagnosis_code),
        lines=[_normalize_line(line) for line in draft.service_lines],
    )


def _normalize_line(draft: LineDraft) -> NormalizedLine:
    code = normalize_procedure_code(draft.code)
    return NormalizedLine(code=code, code_system=procedure_code_system(code), units=draft.units)


def _check_member(draft: SubmissionDraft, member: MemberFacts) -> list[FieldError]:
    if member.linked:
        return []
    return [
        FieldError(
            "member_number",
            "member_not_linked_to_practice",
            f"No member with number '{draft.member_number}' is linked to your practice. "
            "Check the number on the member's insurance card. If it is correct, the patient "
            "needs to be linked to your practice before you can submit for them.",
        )
    ]


def _check_diagnosis(diagnosis_code: str) -> list[FieldError]:
    if normalize_icd10(diagnosis_code) is not None:
        return []
    return [
        FieldError(
            "diagnosis_code",
            "invalid_icd10_code",
            f"'{diagnosis_code}' is not a valid ICD-10-CM code. Expected a letter, two "
            "characters, and optionally a dot plus up to 4 more, e.g. M17.11.",
        )
    ]


def _check_date_of_service(dos: date, today: date) -> list[FieldError]:
    if dos < today:
        return [
            FieldError(
                "date_of_service",
                "date_of_service_in_past",
                f"The date of service {dos.isoformat()} is before today ({today.isoformat()}, "
                "your practice's local date). Procedures that have already happened must go "
                "through retro review, not prior authorization.",
            )
        ]
    latest = latest_allowed_date_of_service(today)
    if dos > latest:
        years = "1 year" if MAX_YEARS_AHEAD == 1 else f"{MAX_YEARS_AHEAD} years"
        return [
            FieldError(
                "date_of_service",
                "date_of_service_too_far_ahead",
                f"The date of service {dos.isoformat()} is more than {years} out. "
                f"The latest date accepted today is {latest.isoformat()}.",
            )
        ]
    return []


def _check_coverage(dos: date, today: date, member: MemberFacts) -> list[FieldError]:
    # Only meaningful for a known member and a date we'd otherwise accept; anything else
    # already has its own error, and a second one would mislead.
    if not member.linked or dos < today or member.covered_on(dos):
        return []
    return [
        FieldError(
            "date_of_service",
            "no_active_coverage",
            f"The member does not have active coverage on {dos.isoformat()}. "
            "Verify the member's eligibility and the planned date of service.",
        )
    ]


def _check_service_lines(drafts: list[LineDraft]) -> list[FieldError]:
    errors = _check_line_count(len(drafts))
    first_index_by_code: dict[str, int] = {}
    for index, draft in enumerate(drafts):
        path = f"service_lines[{index}]"
        code = normalize_procedure_code(draft.code)
        if procedure_code_system(code) is None:
            errors.append(_invalid_code_error(path, draft.code))
        elif code in first_index_by_code:
            errors.append(_duplicate_code_error(path, code, first_index_by_code[code]))
        else:
            first_index_by_code[code] = index
        errors.extend(_check_units(path, draft))
    return errors


def _check_line_count(count: int) -> list[FieldError]:
    if count == 0:
        return [
            FieldError(
                "service_lines",
                "no_service_lines",
                "Include at least one procedure (a CPT or HCPCS code with a number of units).",
            )
        ]
    if count > MAX_SERVICE_LINES:
        return [
            FieldError(
                "service_lines",
                "too_many_service_lines",
                f"A request can include at most {MAX_SERVICE_LINES} procedures; this one has "
                f"{count}. Split it into multiple requests.",
            )
        ]
    return []


def _invalid_code_error(path: str, raw_code: str) -> FieldError:
    return FieldError(
        f"{path}.code",
        "invalid_procedure_code",
        f"'{raw_code}' is not a valid CPT or HCPCS code. CPT codes are 5 characters "
        "(e.g. 27447, or 4 digits plus F/T/U); HCPCS Level II codes are a letter A-V "
        "followed by 4 digits (e.g. E0601).",
    )


def _duplicate_code_error(path: str, code: str, first_index: int) -> FieldError:
    return FieldError(
        f"{path}.code",
        "duplicate_procedure_code",
        f"Code {code} is already listed at service_lines[{first_index}]. "
        "List each code once and put the total in `units`.",
    )


def _check_units(path: str, draft: LineDraft) -> list[FieldError]:
    if draft.units < 1:
        return [FieldError(f"{path}.units", "units_too_low", "Units must be at least 1.")]
    if draft.units > ABSOLUTE_MAX_UNITS:
        return [
            FieldError(
                f"{path}.units",
                "units_too_high",
                f"Units cannot exceed {ABSOLUTE_MAX_UNITS}; {draft.units} was submitted.",
            )
        ]
    if draft.units > TYPICAL_MAX_UNITS and not draft.confirm_high_units:
        return [
            FieldError(
                f"{path}.units",
                "units_require_confirmation",
                f"{draft.units} units is unusually high (more than {TYPICAL_MAX_UNITS}) and is "
                "usually a typo. Correct the units, or if the amount is intended, resubmit with "
                "`confirm_high_units: true` on this procedure.",
            )
        ]
    return []
