from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import select

from app import seed as s
from app.auth import Principal
from app.db import SessionLocal
from app.domain.submission_rules import LineDraft, SubmissionDraft
from app.models import AuditEvent, Role
from app.services.attempts import AttemptLog, SubmissionContext
from app.services.audit import AuditTrail
from app.services.submissions import SubmissionService
from tests.helpers import (
    ADMIN,
    CHICAGO_OFFICE,
    HONOLULU_OFFICE,
    MEMBER_ALEX,
    NURSE,
    PORTLAND_OFFICE,
    SUBMISSIONS,
    error_codes,
    submission,
    submit,
)


def post(client, headers=PORTLAND_OFFICE, **overrides):
    return client.post(SUBMISSIONS, json=submission(**overrides), headers=headers)


def attempts_for(client, correlation_id: str) -> list[dict]:
    return client.get(f"/v1/admin/submission-attempts?correlation_id={correlation_id}", headers=ADMIN).json()


# --- Accepted submissions -------------------------------------------------------------------


def test_valid_submission_is_queued_in_canonical_form(client):
    body = submit(client, diagnosis_code="m1711", service_lines=[{"code": " e0601 ", "units": 3}])
    assert body["status"] == "pending_review"
    assert body["diagnosis_code"] == "M17.11"
    line = body["service_lines"][0]
    assert (line["code"], line["code_system"], line["units"], line["outcome"]) == ("E0601", "HCPCS", 3, None)


def test_valid_submission_is_audited(client):
    body = submit(client)
    with SessionLocal() as session:
        actions = session.scalars(select(AuditEvent.action).where(AuditEvent.request_id == body["id"])).all()
    assert actions == ["request.submitted"]


# --- Rejections -----------------------------------------------------------------------------


def test_every_problem_is_reported_at_once_with_the_field_to_fix(client):
    response = post(
        client,
        diagnosis_code="XYZ",
        date_of_service="2026-06-01",
        service_lines=[{"code": "123", "units": 31}, {"code": "27447", "units": 0}],
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_failed"
    assert set(error_codes(response)) == {
        ("diagnosis_code", "invalid_icd10_code"),
        ("date_of_service", "date_of_service_in_past"),
        ("service_lines[0].code", "invalid_procedure_code"),
        ("service_lines[0].units", "units_require_confirmation"),
        ("service_lines[1].units", "units_too_low"),
    }


def test_error_body_carries_the_correlation_id(client):
    response = post(client, diagnosis_code="XYZ")
    assert response.json()["error"]["correlation_id"] == response.headers["X-Correlation-ID"]


def test_confirmed_high_units_are_accepted(client):
    lines = [{"code": "J1745", "units": 40, "confirm_high_units": True}]
    assert post(client, service_lines=lines).status_code == 201


def test_units_above_the_absolute_maximum_are_rejected_even_if_confirmed(client):
    lines = [{"code": "J1745", "units": 1000, "confirm_high_units": True}]
    assert error_codes(post(client, service_lines=lines)) == [("service_lines[0].units", "units_too_high")]


def test_duplicate_procedure_codes_are_rejected(client):
    lines = [{"code": "27447", "units": 1}, {"code": "27447", "units": 1}]
    assert error_codes(post(client, service_lines=lines)) == [
        ("service_lines[1].code", "duplicate_procedure_code")
    ]


@pytest.mark.parametrize("member_number", ["M999999", "M100004"], ids=["unknown", "linked-elsewhere"])
def test_unknown_and_unlinked_members_get_the_same_answer(client, member_number):
    response = post(client, member_number=member_number)
    assert error_codes(response) == [("member_number", "member_not_linked_to_practice")]


def test_member_without_coverage_on_date_of_service_is_rejected(client):
    assert error_codes(post(client, member_number="M100003")) == [("date_of_service", "no_active_coverage")]


@pytest.mark.parametrize("date_of_service", ["2026-06-15", "2027-06-15"], ids=["today", "one-year-out"])
def test_date_of_service_window_includes_both_ends(client, date_of_service):
    # Fixed clock: 2026-06-15 in Maine.
    assert post(client, date_of_service=date_of_service).status_code == 201


def test_date_of_service_more_than_a_year_out_is_rejected(client):
    response = post(client, date_of_service="2027-06-16")
    assert error_codes(response) == [("date_of_service", "date_of_service_too_far_ahead")]


def test_today_is_the_practice_local_date_in_hawaii(client):
    # At 08:00 UTC it is still the 14th in Honolulu...
    response = post(client, headers=HONOLULU_OFFICE, member_number="M100002", date_of_service="2026-06-14")
    assert response.status_code == 201, response.text


def test_today_is_the_practice_local_date_in_maine(client):
    # ...but already the 15th in Maine.
    response = post(client, date_of_service="2026-06-14")
    assert error_codes(response) == [("date_of_service", "date_of_service_in_past")]


def test_malformed_body_uses_the_same_error_shape(client):
    body = submission(service_lines=[{"code": "27447", "unit": 1}])
    del body["date_of_service"]
    response = client.post(SUBMISSIONS, json=body, headers=PORTLAND_OFFICE)
    assert response.status_code == 422
    assert set(error_codes(response)) == {
        ("date_of_service", "missing"),
        ("service_lines[0].units", "missing"),
        ("service_lines[0].unit", "extra_forbidden"),
    }


@pytest.mark.parametrize("headers", [MEMBER_ALEX, NURSE, ADMIN], ids=["member", "reviewer", "admin"])
def test_only_provider_offices_can_submit(client, headers):
    assert post(client, headers=headers).status_code == 403


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer nope"}], ids=["missing", "invalid"])
def test_submitting_requires_a_valid_token(client, headers):
    assert post(client, headers=headers).status_code == 401


# --- Idempotency ----------------------------------------------------------------------------


def test_retry_with_the_same_key_returns_the_original_request(client):
    headers = PORTLAND_OFFICE | {"Idempotency-Key": "batch-42-item-7"}
    first = post(client, headers=headers)
    retry = post(client, headers=headers)
    assert (first.status_code, retry.status_code) == (201, 200)
    assert first.json()["id"] == retry.json()["id"]


def test_reusing_a_key_for_a_different_body_is_a_conflict(client):
    headers = PORTLAND_OFFICE | {"Idempotency-Key": "batch-42-item-7"}
    post(client, headers=headers)
    response = post(client, headers=headers, diagnosis_code="M17.12")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "idempotency_key_reused"


def test_idempotency_keys_are_scoped_per_practice(client):
    post(client, headers=PORTLAND_OFFICE | {"Idempotency-Key": "shared-key"})
    response = post(
        client, headers=CHICAGO_OFFICE | {"Idempotency-Key": "shared-key"}, member_number="M100004"
    )
    assert response.status_code == 201


def test_concurrent_retries_with_the_same_key_create_one_request(clock):
    office = Principal(user_id=s.USER_PORTLAND_OFFICE, role=Role.PROVIDER_OFFICE, practice_id=s.PORTLAND)
    draft = SubmissionDraft(
        member_number="M100001",
        diagnosis_code="M17.11",
        date_of_service=clock.today_in("America/New_York"),
        service_lines=[LineDraft("27447", 1)],
    )

    def submit_once(_):
        with SessionLocal.begin() as session:
            service = SubmissionService(
                session, clock, AuditTrail(session, clock), AttemptLog(SessionLocal, clock)
            )
            result = service.submit(SubmissionContext(office, "race-key"), draft)
            return result.pa_request.id, result.created

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(submit_once, range(6)))
    assert len({request_id for request_id, _ in results}) == 1
    assert sorted(created for _, created in results) == [False] * 5 + [True]


# --- Support --------------------------------------------------------------------------------


def test_support_can_trace_a_business_rule_rejection(client):
    post(
        client,
        headers=PORTLAND_OFFICE | {"X-Correlation-ID": "office-ticket-881"},
        date_of_service="2020-01-01",
    )
    attempts = attempts_for(client, "office-ticket-881")
    assert [(a["outcome"], a["http_status"]) for a in attempts] == [("rejected", 422)]
    assert attempts[0]["errors"][0]["code"] == "date_of_service_in_past"


def test_support_can_trace_a_malformed_submission(client):
    body = submission()
    del body["member_number"]
    client.post(SUBMISSIONS, json=body, headers=PORTLAND_OFFICE | {"X-Correlation-ID": "office-ticket-882"})
    assert attempts_for(client, "office-ticket-882")[0]["errors"][0]["code"] == "missing"


def test_support_sees_the_response_correlation_id(client):
    response = post(client, headers=PORTLAND_OFFICE | {"X-Correlation-ID": "office-ticket-883"})
    assert response.headers["X-Correlation-ID"] == "office-ticket-883"
    assert attempts_for(client, "office-ticket-883")[0]["outcome"] == "accepted"
