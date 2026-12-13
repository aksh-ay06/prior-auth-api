"""One request per member, procedure and date of service, with or without an Idempotency-Key."""

from concurrent.futures import ThreadPoolExecutor

from sqlalchemy import text

from app import seed as s
from app.auth import Principal
from app.db import SessionLocal, engine
from app.domain.submission_rules import LineDraft, SubmissionDraft
from app.errors import DuplicateRequest
from app.models import Role
from app.services.attempts import AttemptLog, SubmissionContext
from app.services.audit import AuditTrail
from app.services.submissions import SubmissionService
from tests.helpers import (
    ADMIN,
    CHICAGO_OFFICE,
    PORTLAND_OFFICE,
    SUBMISSIONS,
    claim,
    decide,
    error_codes,
    nth_day,
    submission,
    submit,
)


def post(client, headers=PORTLAND_OFFICE, **overrides):
    return client.post(SUBMISSIONS, json=submission(**overrides), headers=headers)


def test_the_same_submission_twice_without_a_key_is_rejected(client):
    first = submit(client)
    response = post(client)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "duplicate_request"
    assert error_codes(response) == [
        ("service_lines[0].code", "duplicate_request"),
        ("service_lines[1].code", "duplicate_request"),
    ]
    assert first["id"] in response.json()["error"]["details"][0]["message"]


def test_only_the_overlapping_procedure_is_reported(client):
    submit(client, service_lines=[{"code": "E0601", "units": 2}])
    response = post(client, service_lines=[{"code": "27447", "units": 1}, {"code": "e0601", "units": 1}])
    assert error_codes(response) == [("service_lines[1].code", "duplicate_request")]


def test_a_denied_procedure_cannot_be_resubmitted_for_the_same_date(client):
    pa_request = claim(client, submit(client)["id"])
    assert decide(client, pa_request, ["denied", "denied"]).status_code == 200
    response = post(client)
    assert response.status_code == 409 and response.json()["error"]["code"] == "duplicate_request"
    assert "appeal" in response.json()["error"]["details"][0]["message"]


def test_the_same_procedure_on_another_date_is_a_new_request(client):
    submit(client)
    assert post(client, date_of_service=nth_day(1)).status_code == 201


def test_another_practices_request_counts_but_is_not_disclosed(client):
    with engine.begin() as connection:
        connection.execute(
            text("INSERT INTO patient_practice_links (member_id, practice_id) VALUES (:m, :p)"),
            {"m": str(s.ALEX), "p": str(s.CHICAGO)},
        )
    portland_request = submit(client)
    response = post(client, headers=CHICAGO_OFFICE)
    assert response.status_code == 409
    message = response.json()["error"]["details"][0]["message"]
    assert "another practice" in message and portland_request["id"] not in message


def test_a_retry_with_the_same_key_is_still_a_replay_not_a_duplicate(client):
    headers = PORTLAND_OFFICE | {"Idempotency-Key": "retry-1"}
    first = post(client, headers=headers)
    second = post(client, headers=headers)
    assert (first.status_code, second.status_code) == (201, 200)
    assert first.json()["id"] == second.json()["id"]


def test_a_new_key_does_not_make_a_duplicate_acceptable(client):
    post(client, headers=PORTLAND_OFFICE | {"Idempotency-Key": "key-a"})
    response = post(client, headers=PORTLAND_OFFICE | {"Idempotency-Key": "key-b"})
    assert response.json()["error"]["code"] == "duplicate_request"


def test_duplicate_rejections_reach_the_support_log(client):
    submit(client)
    post(client, headers=PORTLAND_OFFICE | {"X-Correlation-ID": "dup-ticket-1"})
    attempts = client.get("/v1/admin/submission-attempts?correlation_id=dup-ticket-1", headers=ADMIN).json()
    assert [(a["outcome"], a["http_status"]) for a in attempts] == [("rejected", 409)]


def test_concurrent_identical_submissions_without_a_key_create_one_request(clock):
    office = Principal(user_id=s.USER_PORTLAND_OFFICE, role=Role.PROVIDER_OFFICE, practice_id=s.PORTLAND)
    draft = SubmissionDraft(
        member_number="M100001",
        diagnosis_code="M17.11",
        date_of_service=clock.today_in("America/New_York"),
        service_lines=[LineDraft("27447", 1)],
    )

    def submit_once(_):
        try:
            with SessionLocal.begin() as session:
                service = SubmissionService(
                    session, clock, AuditTrail(session, clock), AttemptLog(session, clock)
                )
                return service.submit(SubmissionContext(office), draft).created
        except DuplicateRequest:
            return False

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(submit_once, range(6)))
    assert sorted(results) == [False] * 5 + [True]
