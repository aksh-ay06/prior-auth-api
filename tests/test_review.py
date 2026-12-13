from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

from sqlalchemy import text

from app import seed as s
from app.auth import Principal
from app.db import SessionLocal, engine
from app.models import Role
from app.services.audit import AuditTrail
from app.services.notifications import NotificationOutbox
from app.services.review import ReviewService
from tests.helpers import (
    ADMIN,
    DR_KEALOHA,
    HONOLULU_OFFICE,
    NURSE,
    PORTLAND_OFFICE,
    assign,
    claim,
    decide,
    error_codes,
    nth_day,
    submit,
)

QUEUE = "/v1/reviewer/queue"
CLAIM_NEXT = "/v1/reviewer/queue/claim-next"


def claim_url(request_id: str) -> str:
    return f"/v1/reviewer/prior-auth-requests/{request_id}/claim"


def decision_url(request_id: str) -> str:
    return f"/v1/reviewer/prior-auth-requests/{request_id}/decision"


def submit_for_jordan(client) -> dict:
    """Jordan is a patient at the Honolulu practice, where Dr. Kealoha works."""
    return submit(client, headers=HONOLULU_OFFICE, member_number="M100002")


# --- Queue and claiming ---------------------------------------------------------------------


def test_queue_lists_oldest_first(client, clock):
    older = submit(client)
    clock.advance(timedelta(minutes=1))
    newer = submit(client, date_of_service=nth_day(1))
    assert [item["id"] for item in client.get(QUEUE, headers=NURSE).json()] == [older["id"], newer["id"]]


def test_claim_next_assigns_the_oldest_request_to_the_caller(client, clock):
    older = submit(client)
    clock.advance(timedelta(minutes=1))
    submit(client, date_of_service=nth_day(1))

    claimed = client.post(CLAIM_NEXT, headers=NURSE).json()
    assert claimed["id"] == older["id"]
    assert claimed["status"] == "in_review"
    assert claimed["assigned_reviewer_user_id"] == str(s.USER_NURSE_CHEN)


def test_claimed_request_leaves_the_queue(client):
    claim(client, submit(client)["id"])
    assert client.get(QUEUE, headers=NURSE).json() == []


def test_another_reviewer_cannot_claim_an_owned_request(client):
    pa_request = claim(client, submit(client)["id"])
    response = client.post(claim_url(pa_request["id"]), headers=DR_KEALOHA)
    assert response.status_code == 409 and response.json()["error"]["code"] == "not_claimable"


def test_claiming_your_own_request_again_is_a_no_op(client, clock):
    pa_request = claim(client, submit(client)["id"])
    clock.advance(timedelta(minutes=5))
    assert claim(client, pa_request["id"])["assigned_at"] == pa_request["assigned_at"]


def test_claim_next_on_empty_queue_returns_204(client):
    assert client.post(CLAIM_NEXT, headers=NURSE).status_code == 204


def test_concurrent_claim_next_never_hands_out_the_same_request(client, clock):
    for day in range(5):
        submit(client, date_of_service=nth_day(day))
    nurse = Principal(user_id=s.USER_NURSE_CHEN, role=Role.REVIEWER)

    def grab(_):
        with SessionLocal.begin() as session:
            reviews = ReviewService(
                session, clock, AuditTrail(session, clock), NotificationOutbox(session, clock)
            )
            pa_request = reviews.claim_next(nurse)
            return pa_request.id if pa_request else None

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(grab, range(8)))
    claimed = [request_id for request_id in results if request_id is not None]
    assert len(claimed) == 5 and len(set(claimed)) == 5


# --- Conflict of interest -------------------------------------------------------------------


def test_queue_hides_patients_the_reviewer_treats(client):
    submit_for_jordan(client)
    alexs = submit(client)
    assert [item["id"] for item in client.get(QUEUE, headers=DR_KEALOHA).json()] == [alexs["id"]]


def test_reviewer_cannot_claim_a_patient_they_treat(client):
    jordans = submit_for_jordan(client)
    response = client.post(claim_url(jordans["id"]), headers=DR_KEALOHA)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "reviewer_conflict_of_interest"


def test_reviewer_cannot_open_a_queued_request_for_a_patient_they_treat(client):
    jordans = submit_for_jordan(client)
    response = client.get(f"/v1/reviewer/prior-auth-requests/{jordans['id']}", headers=DR_KEALOHA)
    assert response.status_code == 404


def test_claim_next_skips_patients_the_reviewer_treats(client):
    submit_for_jordan(client)
    assert client.post(CLAIM_NEXT, headers=DR_KEALOHA).status_code == 204


def test_admin_cannot_assign_a_reviewer_who_treats_the_patient(client):
    jordans = submit_for_jordan(client)
    response = assign(client, jordans["id"], s.USER_DR_KEALOHA)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "reviewer_conflict_of_interest"


# --- Decisions ------------------------------------------------------------------------------


def test_partial_decision_records_who_decided_each_procedure(client):
    pa_request = claim(client, submit(client)["id"])
    assert decide(client, pa_request, ["approved", "denied"]).status_code == 200

    admin_view = client.get(f"/v1/admin/prior-auth-requests/{pa_request['id']}", headers=ADMIN).json()
    lines = admin_view["service_lines"]
    assert admin_view["status"] == "partially_approved"
    assert admin_view["decided_by_user_id"] == str(s.USER_NURSE_CHEN)
    assert [line["outcome"] for line in lines] == ["approved", "denied"]
    assert {line["decided_by_user_id"] for line in lines} == {str(s.USER_NURSE_CHEN)}
    assert lines[0]["denial_reason"] is None
    assert lines[1]["denial_reason"].startswith("Not medically necessary")


def test_all_approved_procedures_approve_the_request(client):
    pa_request = claim(client, submit(client)["id"])
    assert decide(client, pa_request, ["approved", "approved"]).json()["status"] == "approved"


def test_all_denied_procedures_deny_the_request(client):
    pa_request = claim(client, submit(client)["id"])
    assert decide(client, pa_request, ["denied", "denied"]).json()["status"] == "denied"


def test_denials_need_a_reason_and_every_procedure_needs_a_decision(client):
    pa_request = claim(client, submit(client)["id"])
    first_line = pa_request["service_lines"][0]
    body = {"decisions": [{"service_line_id": first_line["id"], "outcome": "denied", "denial_reason": "  "}]}

    response = client.post(decision_url(pa_request["id"]), json=body, headers=NURSE)
    assert response.status_code == 422
    assert set(error_codes(response)) == {
        ("decisions[0].denial_reason", "denial_reason_required"),
        ("decisions", "missing_decision"),
    }


def test_approvals_cannot_carry_a_reason_and_lines_cannot_be_decided_twice(client):
    pa_request = claim(client, submit(client)["id"])
    first_line = pa_request["service_lines"][0]
    body = {
        "decisions": [
            {"service_line_id": first_line["id"], "outcome": "approved", "denial_reason": "n/a"},
            {"service_line_id": first_line["id"], "outcome": "approved"},
        ]
    }

    response = client.post(decision_url(pa_request["id"]), json=body, headers=NURSE)
    assert response.status_code == 422
    assert set(error_codes(response)) == {
        ("decisions[0].denial_reason", "reason_on_approval"),
        ("decisions[1].service_line_id", "duplicate_decision"),
        ("decisions", "missing_decision"),
    }


def test_rejected_decision_leaves_the_request_undecided(client):
    pa_request = claim(client, submit(client)["id"])
    assert decide(client, pa_request, ["approved", "denied"], denial_reason="").status_code == 422
    view = client.get(f"/v1/reviewer/prior-auth-requests/{pa_request['id']}", headers=NURSE).json()
    assert view["status"] == "in_review"


def test_unclaimed_request_cannot_be_decided(client):
    response = decide(client, submit(client), ["approved", "approved"])
    assert response.status_code == 409 and response.json()["error"]["code"] == "not_assigned_to_you"


def test_only_the_assigned_reviewer_can_decide(client):
    pa_request = claim(client, submit(client)["id"])
    response = decide(client, pa_request, ["approved", "approved"], headers=DR_KEALOHA)
    assert response.status_code == 409 and response.json()["error"]["code"] == "not_assigned_to_you"


def test_decisions_are_final(client):
    pa_request = claim(client, submit(client)["id"])
    decide(client, pa_request, ["approved", "approved"])
    response = decide(client, pa_request, ["denied", "denied"])
    assert response.status_code == 409 and response.json()["error"]["code"] == "already_decided"


def test_decided_requests_cannot_be_reassigned(client):
    pa_request = claim(client, submit(client)["id"])
    decide(client, pa_request, ["approved", "approved"])
    response = assign(client, pa_request["id"], None)
    assert response.status_code == 409 and response.json()["error"]["code"] == "already_decided"


# --- Admin reassignment ---------------------------------------------------------------------


def test_admin_hands_a_request_to_another_reviewer(client):
    pa_request = claim(client, submit(client)["id"])
    response = assign(client, pa_request["id"], s.USER_DR_KEALOHA)
    assert response.json()["assigned_reviewer_user_id"] == str(s.USER_DR_KEALOHA)


def test_original_reviewer_loses_a_reassigned_request(client):
    pa_request = claim(client, submit(client)["id"])
    assign(client, pa_request["id"], s.USER_DR_KEALOHA)
    assert (
        decide(client, pa_request, ["approved", "approved"]).json()["error"]["code"] == "not_assigned_to_you"
    )
    assert decide(client, pa_request, ["approved", "approved"], headers=DR_KEALOHA).status_code == 200


def test_admin_returns_a_request_to_the_queue(client):
    pa_request = claim(client, submit(client)["id"])
    response = assign(client, pa_request["id"], None)
    assert response.json()["status"] == "pending_review"
    assert response.json()["assigned_reviewer_user_id"] is None


def test_requests_can_only_be_assigned_to_reviewers(client):
    pa_request = claim(client, submit(client)["id"])
    response = assign(client, pa_request["id"], s.USER_ADMIN)
    assert response.status_code == 422
    assert error_codes(response) == [("reviewer_user_id", "not_a_reviewer")]


# --- Wishlist -------------------------------------------------------------------------------


def test_reviewer_workload_counts_open_requests_only(client):
    claim(client, submit(client, date_of_service=nth_day(0))["id"])
    claim(client, submit(client, date_of_service=nth_day(1))["id"])
    decide(client, claim(client, submit(client, date_of_service=nth_day(2))["id"]), ["approved", "approved"])
    claim(client, submit(client, date_of_service=nth_day(3))["id"], headers=DR_KEALOHA)

    workload = client.get("/v1/admin/reviewer-workload", headers=ADMIN).json()
    assert [(w["display_name"], w["open_requests"]) for w in workload] == [
        ("Riley Chen, RN", 2),
        ("Dr. Morgan Kealoha", 1),
    ]


def poll(client, headers=PORTLAND_OFFICE, cursor: str | None = None) -> dict:
    query = f"?cursor={cursor}" if cursor else ""
    return client.get(f"/v1/provider/notifications{query}", headers=headers).json()


def test_office_is_notified_of_decisions(client):
    pa_request = claim(client, submit(client)["id"])
    decide(client, pa_request, ["approved", "denied"])
    notifications = poll(client)["notifications"]
    assert [(n["request_id"], n["status"]) for n in notifications] == [
        (pa_request["id"], "partially_approved")
    ]


def test_notifications_resume_from_the_cursor(client):
    decide(client, claim(client, submit(client)["id"]), ["approved", "approved"])
    first = poll(client)
    second = poll(client, cursor=first["next_cursor"])
    assert second == {"notifications": [], "next_cursor": first["next_cursor"]}


def test_offices_only_get_their_own_notifications(client):
    decide(client, claim(client, submit(client)["id"]), ["approved", "approved"])
    assert poll(client, headers=HONOLULU_OFFICE)["notifications"] == []


def test_a_cursor_not_issued_by_the_api_is_rejected(client):
    response = client.get("/v1/provider/notifications?cursor=%%%", headers=PORTLAND_OFFICE)
    assert response.status_code == 422 and error_codes(response) == [("cursor", "invalid_cursor")]


# --- Coverage at decision time --------------------------------------------------------------


def end_alexs_coverage_before_the_date_of_service():
    """Coverage ends while the request waits in the queue (the default date is 2026-07-01)."""
    with engine.begin() as connection:
        connection.execute(
            text("UPDATE coverages SET end_date = '2026-06-20' WHERE member_id = :member"),
            {"member": str(s.ALEX)},
        )


def test_approvals_are_refused_once_coverage_has_ended(client):
    pa_request = claim(client, submit(client)["id"])
    end_alexs_coverage_before_the_date_of_service()

    response = decide(client, pa_request, ["approved", "denied"])
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "coverage_ended"
    assert error_codes(response) == [("decisions[0].outcome", "coverage_ended")]


def test_a_request_whose_coverage_ended_can_still_be_denied(client):
    pa_request = claim(client, submit(client)["id"])
    end_alexs_coverage_before_the_date_of_service()
    response = decide(
        client, pa_request, ["denied", "denied"], denial_reason="Not eligible on date of service."
    )
    assert response.status_code == 200 and response.json()["status"] == "denied"
