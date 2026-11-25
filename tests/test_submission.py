from sqlalchemy import select

from app.db import SessionLocal
from app.models import AuditEvent
from tests.helpers import (
    ADMIN,
    CHICAGO_OFFICE,
    HONOLULU_OFFICE,
    PORTLAND_OFFICE,
    error_codes,
    submission,
    submit,
)

URL = "/v1/provider/prior-auth-requests"


def test_valid_submission_is_queued_and_audited(client):
    body = submit(client, diagnosis_code="m1711", service_lines=[{"code": " e0601 ", "units": 3}])

    assert body["status"] == "pending_review"
    assert body["diagnosis_code"] == "M17.11"  # normalized
    assert body["service_lines"][0] | {"id": None} == {
        "id": None,
        "code": "E0601",
        "code_system": "HCPCS",
        "units": 3,
        "outcome": None,
        "denial_reason": None,
    }
    with SessionLocal() as s:
        actions = s.scalars(select(AuditEvent.action).where(AuditEvent.request_id == body["id"])).all()
    assert actions == ["request.submitted"]


def test_every_problem_is_reported_at_once_with_the_field_to_fix(client):
    r = client.post(
        URL,
        json=submission(
            diagnosis_code="XYZ",
            date_of_service="2026-06-01",
            service_lines=[{"code": "123", "units": 31}, {"code": "27447", "units": 0}],
        ),
        headers=PORTLAND_OFFICE,
    )
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "validation_failed"
    assert set(error_codes(r)) == {
        ("diagnosis_code", "invalid_icd10_code"),
        ("date_of_service", "date_of_service_in_past"),
        ("service_lines[0].code", "invalid_procedure_code"),
        ("service_lines[0].units", "units_require_confirmation"),
        ("service_lines[1].units", "units_too_low"),
    }
    assert r.json()["error"]["correlation_id"] == r.headers["X-Correlation-ID"]


def test_high_units_are_accepted_only_when_confirmed(client):
    lines = [{"code": "J1745", "units": 40, "confirm_high_units": True}]
    assert client.post(URL, json=submission(service_lines=lines), headers=PORTLAND_OFFICE).status_code == 201

    lines = [{"code": "J1745", "units": 1000, "confirm_high_units": True}]
    r = client.post(URL, json=submission(service_lines=lines), headers=PORTLAND_OFFICE)
    assert error_codes(r) == [("service_lines[0].units", "units_too_high")]


def test_duplicate_procedure_codes_are_rejected(client):
    lines = [{"code": "27447", "units": 1}, {"code": "27447", "units": 1}]
    r = client.post(URL, json=submission(service_lines=lines), headers=PORTLAND_OFFICE)
    assert error_codes(r) == [("service_lines[1].code", "duplicate_procedure_code")]


def test_unknown_and_unlinked_members_get_the_same_answer(client):
    unknown = client.post(URL, json=submission(member_number="M999999"), headers=PORTLAND_OFFICE)
    unlinked = client.post(URL, json=submission(member_number="M100004"), headers=PORTLAND_OFFICE)
    for r in (unknown, unlinked):
        assert error_codes(r) == [("member_number", "member_not_linked_to_practice")]


def test_member_without_coverage_on_date_of_service_is_rejected(client):
    r = client.post(URL, json=submission(member_number="M100003"), headers=PORTLAND_OFFICE)
    assert error_codes(r) == [("date_of_service", "no_active_coverage")]


def test_date_of_service_window_is_today_through_one_year(client):
    # Fixed clock: 2026-06-15 in Maine.
    assert client.post(URL, json=submission(date_of_service="2026-06-15"), headers=PORTLAND_OFFICE).status_code == 201
    assert client.post(URL, json=submission(date_of_service="2027-06-15"), headers=PORTLAND_OFFICE).status_code == 201
    r = client.post(URL, json=submission(date_of_service="2027-06-16"), headers=PORTLAND_OFFICE)
    assert error_codes(r) == [("date_of_service", "date_of_service_too_far_ahead")]


def test_today_is_the_practice_local_date(client):
    # At 08:00 UTC it is still the 14th in Honolulu, so the 14th is "today" there...
    r = client.post(URL, json=submission(member_number="M100002", date_of_service="2026-06-14"), headers=HONOLULU_OFFICE)
    assert r.status_code == 201, r.text
    # ...but already "yesterday" in Maine.
    r = client.post(URL, json=submission(date_of_service="2026-06-14"), headers=PORTLAND_OFFICE)
    assert error_codes(r) == [("date_of_service", "date_of_service_in_past")]


def test_malformed_body_uses_the_same_error_shape(client):
    body = submission()
    body["service_lines"] = [{"code": "27447", "unit": 1}]
    del body["date_of_service"]
    r = client.post(URL, json=body, headers=PORTLAND_OFFICE)
    assert r.status_code == 422
    assert set(error_codes(r)) == {
        ("date_of_service", "missing"),
        ("service_lines[0].units", "missing"),
        ("service_lines[0].unit", "extra_forbidden"),
    }


def test_idempotent_retry_returns_the_original_request(client):
    headers = PORTLAND_OFFICE | {"Idempotency-Key": "batch-42-item-7"}
    first = client.post(URL, json=submission(), headers=headers)
    retry = client.post(URL, json=submission(), headers=headers)
    assert (first.status_code, retry.status_code) == (201, 200)
    assert first.json()["id"] == retry.json()["id"]

    different = client.post(URL, json=submission(diagnosis_code="M17.12"), headers=headers)
    assert different.status_code == 409
    assert different.json()["error"]["code"] == "idempotency_key_reused"

    # Keys are scoped per practice.
    other = client.post(URL, json=submission(member_number="M100004"), headers=CHICAGO_OFFICE | {"Idempotency-Key": "batch-42-item-7"})
    assert other.status_code == 201


def test_support_can_trace_a_failed_submission_by_correlation_id(client):
    r = client.post(
        URL,
        json=submission(date_of_service="2020-01-01"),
        headers=PORTLAND_OFFICE | {"X-Correlation-ID": "office-ticket-881"},
    )
    assert r.status_code == 422 and r.headers["X-Correlation-ID"] == "office-ticket-881"

    body = submission()
    del body["member_number"]
    client.post(URL, json=body, headers=PORTLAND_OFFICE | {"X-Correlation-ID": "office-ticket-882"})

    found = client.get("/v1/admin/submission-attempts?correlation_id=office-ticket-881", headers=ADMIN).json()
    assert [(a["outcome"], a["http_status"]) for a in found] == [("rejected", 422)]
    assert found[0]["errors"][0]["code"] == "date_of_service_in_past"

    found = client.get("/v1/admin/submission-attempts?correlation_id=office-ticket-882", headers=ADMIN).json()
    assert found[0]["errors"][0]["code"] == "missing"


def test_only_provider_offices_can_submit(client):
    from tests.helpers import MEMBER_ALEX, NURSE

    for headers in (MEMBER_ALEX, NURSE, ADMIN):
        r = client.post(URL, json=submission(), headers=headers)
        assert r.status_code == 403
    assert client.post(URL, json=submission()).status_code == 401
    assert client.post(URL, json=submission(), headers={"Authorization": "Bearer nope"}).status_code == 401
