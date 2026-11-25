"""Business rules for accepting a prior authorization submission.

Every rule lives here, as plain code over plain data, so that when the UM team changes a
threshold or adds a rule there is exactly one place to edit and it's trivially unit-testable.

Rules collect *all* problems instead of stopping at the first one: offices told us they
can't tell why a submission was rejected, so we tell them everything to fix in one response.
"""

from dataclasses import dataclass
from datetime import date

from app.domain.codes import normalize_icd10, normalize_procedure_code, procedure_code_system
from app.errors import FieldError
from app.models import CodeSystem

MAX_SERVICE_LINES = 20
TYPICAL_MAX_UNITS = 30  # above this is "almost always a typo" -> needs explicit confirmation
ABSOLUTE_MAX_UNITS = 999  # above this is never legitimate
MAX_DAYS_AHEAD_DESCRIPTION = "one year"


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

    `linked` is False both when the member doesn't exist and when they aren't linked to the
    practice, so a rejection never reveals whether someone is enrolled with us."""

    linked: bool
    coverages: list[CoveragePeriod]


@dataclass(frozen=True)
class NormalizedLine:
    code: str
    code_system: CodeSystem
    units: int


@dataclass(frozen=True)
class NormalizedSubmission:
    diagnosis_code: str
    lines: list[NormalizedLine]


def latest_allowed_date_of_service(today: date) -> date:
    """Same calendar day next year (Feb 29 -> Feb 28)."""
    try:
        return today.replace(year=today.year + 1)
    except ValueError:
        return today.replace(year=today.year + 1, day=28)


def check_submission(
    draft: SubmissionDraft, today: date, member: MemberFacts
) -> tuple[NormalizedSubmission | None, list[FieldError]]:
    """Validate a draft. `today` is the submitting practice's local date.

    Returns the normalized submission if there are no errors, else (None, errors)."""
    errors: list[FieldError] = []

    if not member.linked:
        errors.append(
            FieldError(
                "member_number",
                "member_not_linked_to_practice",
                f"No member with number '{draft.member_number}' is linked to your practice. "
                "Check the number on the member's insurance card. If it is correct, the patient "
                "needs to be linked to your practice before you can submit for them.",
            )
        )

    diagnosis = normalize_icd10(draft.diagnosis_code)
    if diagnosis is None:
        errors.append(
            FieldError(
                "diagnosis_code",
                "invalid_icd10_code",
                f"'{draft.diagnosis_code}' is not a valid ICD-10-CM code. Expected a letter, two "
                "characters, and optionally a dot plus up to 4 more, e.g. M17.11.",
            )
        )

    errors.extend(_check_date_of_service(draft.date_of_service, today))

    if member.linked and today <= draft.date_of_service and not any(
        c.covers(draft.date_of_service) for c in member.coverages
    ):
        errors.append(
            FieldError(
                "date_of_service",
                "no_active_coverage",
                f"The member does not have active coverage on {draft.date_of_service.isoformat()}. "
                "Verify the member's eligibility and the planned date of service.",
            )
        )

    lines, line_errors = _check_service_lines(draft.service_lines)
    errors.extend(line_errors)

    if errors:
        return None, errors
    assert diagnosis is not None
    return NormalizedSubmission(diagnosis_code=diagnosis, lines=lines), []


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
        return [
            FieldError(
                "date_of_service",
                "date_of_service_too_far_ahead",
                f"The date of service {dos.isoformat()} is more than {MAX_DAYS_AHEAD_DESCRIPTION} "
                f"out. The latest date accepted today is {latest.isoformat()}.",
            )
        ]
    return []


def _check_service_lines(drafts: list[LineDraft]) -> tuple[list[NormalizedLine], list[FieldError]]:
    errors: list[FieldError] = []
    if not drafts:
        errors.append(
            FieldError(
                "service_lines",
                "no_service_lines",
                "Include at least one procedure (a CPT or HCPCS code with a number of units).",
            )
        )
    if len(drafts) > MAX_SERVICE_LINES:
        errors.append(
            FieldError(
                "service_lines",
                "too_many_service_lines",
                f"A request can include at most {MAX_SERVICE_LINES} procedures; this one has "
                f"{len(drafts)}. Split it into multiple requests.",
            )
        )

    lines: list[NormalizedLine] = []
    first_index_by_code: dict[str, int] = {}
    for i, draft in enumerate(drafts):
        path = f"service_lines[{i}]"
        code = normalize_procedure_code(draft.code)
        system = procedure_code_system(code)
        if system is None:
            errors.append(
                FieldError(
                    f"{path}.code",
                    "invalid_procedure_code",
                    f"'{draft.code}' is not a valid CPT or HCPCS code. CPT codes are 5 characters "
                    "(e.g. 27447, or 4 digits plus F/T/U); HCPCS Level II codes are a letter A-V "
                    "followed by 4 digits (e.g. E0601).",
                )
            )
        elif code in first_index_by_code:
            errors.append(
                FieldError(
                    f"{path}.code",
                    "duplicate_procedure_code",
                    f"Code {code} is already listed at service_lines[{first_index_by_code[code]}]. "
                    "List each code once and put the total in `units`.",
                )
            )
        else:
            first_index_by_code[code] = i

        errors.extend(_check_units(path, draft))
        if system is not None:
            lines.append(NormalizedLine(code=code, code_system=system, units=draft.units))
    return lines, errors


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
