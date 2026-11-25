from datetime import timedelta

from app import seed as s
from tests.helpers import (
    ADMIN,
    DR_KEALOHA,
    HONOLULU_OFFICE,
    NURSE,
    PORTLAND_OFFICE,
    claim,
    decide,
    error_codes,
    submit,
)


def test_reviewer_claims_from_queue_and_owns_the_request(client, clock):
    older = submit(client)
    clock.advance(timedelta(minutes=1))
    submit(client)

    queue = client.get("/v1/reviewer/queue", headers=NURSE).json()
    assert queue[0]["id"] == older["id"] and len(queue) == 2

    r = client.post("/v1/reviewer/queue/claim-next", headers=NURSE)
    assert r.status_code == 200 and r.json()["id"] == older["id"]
    assert r.json()["status"] == "in_review"
    assert r.json()["assigned_reviewer_user_id"] == str(s.USER_NURSE_CHEN)

    # It's no longer in the queue, and nobody else can take it.
    assert len(client.get("/v1/reviewer/queue", headers=NURSE).json()) == 1
    r = client.post(f"/v1/reviewer/prior-auth-requests/{older['id']}/claim", headers=DR_KEALOHA)
    assert r.status_code == 409 and r.json()["error"]["code"] == "not_claimable"


def test_claim_next_on_empty_queue_returns_204(client):
    assert client.post("/v1/reviewer/queue/claim-next", headers=NURSE).status_code == 204


def test_reviewer_never_gets_a_request_for_a_patient_they_treat(client):
    # Dr. Kealoha practices at the Honolulu practice, where Jordan is a patient.
    jordans = submit(client, headers=HONOLULU_OFFICE, member_number="M100002")
    alexs = submit(client)

    queue = client.get("/v1/reviewer/queue", headers=DR_KEALOHA).json()
    assert [q["id"] for q in queue] == [alexs["id"]]

    r = client.post(f"/v1/reviewer/prior-auth-requests/{jordans['id']}/claim", headers=DR_KEALOHA)
    assert r.status_code == 409 and r.json()["error"]["code"] == "reviewer_conflict_of_interest"
    assert client.get(f"/v1/reviewer/prior-auth-requests/{jordans['id']}", headers=DR_KEALOHA).status_code == 404

    # claim-next skips it too.
    assert client.post("/v1/reviewer/queue/claim-next", headers=DR_KEALOHA).json()["id"] == alexs["id"]
    assert client.post("/v1/reviewer/queue/claim-next", headers=DR_KEALOHA).status_code == 204

    # And an admin can't hand it to them.
    r = client.put(
        f"/v1/admin/prior-auth-requests/{jordans['id']}/assignment",
        json={"reviewer_user_id": str(s.USER_DR_KEALOHA)},
        headers=ADMIN,
    )
    assert r.status_code == 409 and r.json()["error"]["code"] == "reviewer_conflict_of_interest"


def test_partial_decision_records_who_decided_each_procedure(client):
    request = claim(client, submit(client)["id"])
    r = decide(client, request, ["approved", "denied"])
    assert r.status_code == 200, r.text

    admin_view = client.get(f"/v1/admin/prior-auth-requests/{request['id']}", headers=ADMIN).json()
    assert admin_view["status"] == "partially_approved"
    assert admin_view["decided_by_user_id"] == str(s.USER_NURSE_CHEN)
    assert [l["outcome"] for l in admin_view["service_lines"]] == ["approved", "denied"]
    assert all(l["decided_by_user_id"] == str(s.USER_NURSE_CHEN) for l in admin_view["service_lines"])
    assert admin_view["service_lines"][0]["denial_reason"] is None
    assert admin_view["service_lines"][1]["denial_reason"].startswith("Not medically necessary")


def test_all_approved_and_all_denied(client):
    a = claim(client, submit(client)["id"])
    assert decide(client, a, ["approved", "approved"]).json()["status"] == "approved"
    d = claim(client, submit(client)["id"])
    assert decide(client, d, ["denied", "denied"]).json()["status"] == "denied"


def test_decision_must_cover_every_procedure_and_denials_need_reasons(client):
    request = claim(client, submit(client)["id"])
    line1, line2 = request["service_lines"]
    url = f"/v1/reviewer/prior-auth-requests/{request['id']}/decision"

    r = client.post(url, json={"decisions": [{"service_line_id": line1["id"], "outcome": "denied", "denial_reason": "  "}]}, headers=NURSE)
    assert r.status_code == 422
    assert set(error_codes(r)) == {
        ("decisions[0].denial_reason", "denial_reason_required"),
        ("decisions", "missing_decision"),
    }

    r = client.post(
        url,
        json={
            "decisions": [
                {"service_line_id": line1["id"], "outcome": "approved", "denial_reason": "n/a"},
                {"service_line_id": line1["id"], "outcome": "approved"},
                {"service_line_id": line2["id"], "outcome": "maybe"},
            ]
        },
        headers=NURSE,
    )
    assert r.status_code == 422
    assert ("decisions[2].outcome", "enum") in error_codes(r)

    # Nothing was recorded.
    assert client.get(f"/v1/reviewer/prior-auth-requests/{request['id']}", headers=NURSE).json()["status"] == "in_review"


def test_only_the_assigned_reviewer_can_decide(client):
    pending = submit(client)
    r = decide(client, pending, ["approved", "approved"])
    assert r.status_code == 409 and r.json()["error"]["code"] == "not_assigned_to_you"

    request = claim(client, pending["id"])
    r = decide(client, request, ["approved", "approved"], headers=DR_KEALOHA)
    assert r.status_code == 409 and r.json()["error"]["code"] == "not_assigned_to_you"


def test_decisions_are_final(client):
    request = claim(client, submit(client)["id"])
    assert decide(client, request, ["approved", "approved"]).status_code == 200
    r = decide(client, request, ["denied", "denied"])
    assert r.status_code == 409 and r.json()["error"]["code"] == "already_decided"

    r = client.put(f"/v1/admin/prior-auth-requests/{request['id']}/assignment", json={"reviewer_user_id": None}, headers=ADMIN)
    assert r.status_code == 409


def test_admin_reassigns_and_returns_to_queue(client):
    request = claim(client, submit(client)["id"])
    url = f"/v1/admin/prior-auth-requests/{request['id']}/assignment"

    r = client.put(url, json={"reviewer_user_id": str(s.USER_DR_KEALOHA)}, headers=ADMIN)
    assert r.status_code == 200 and r.json()["assigned_reviewer_user_id"] == str(s.USER_DR_KEALOHA)
    # The original reviewer has lost it.
    assert decide(client, request, ["approved", "approved"]).json()["error"]["code"] == "not_assigned_to_you"
    assert decide(client, request, ["approved", "approved"], headers=DR_KEALOHA).status_code == 200

    other = claim(client, submit(client)["id"])
    r = client.put(f"/v1/admin/prior-auth-requests/{other['id']}/assignment", json={"reviewer_user_id": None}, headers=ADMIN)
    assert r.json()["status"] == "pending_review" and r.json()["assigned_reviewer_user_id"] is None

    r = client.put(url.replace(request["id"], other["id"]), json={"reviewer_user_id": str(s.USER_ADMIN)}, headers=ADMIN)
    assert r.status_code == 422 and error_codes(r) == [("reviewer_user_id", "not_a_reviewer")]


def test_reviewer_workload(client):
    claim(client, submit(client)["id"])
    claim(client, submit(client)["id"])
    decide(client, claim(client, submit(client)["id"]), ["approved", "approved"])
    claim(client, submit(client)["id"], headers=DR_KEALOHA)

    workload = client.get("/v1/admin/reviewer-workload", headers=ADMIN).json()
    assert [(w["display_name"], w["open_requests"]) for w in workload] == [
        ("Riley Chen, RN", 2),
        ("Dr. Morgan Kealoha", 1),
    ]


def test_office_is_notified_of_decisions(client):
    request = claim(client, submit(client)["id"])
    decide(client, request, ["approved", "denied"])
    notes = client.get("/v1/provider/notifications", headers=PORTLAND_OFFICE).json()
    assert [(n["request_id"], n["status"]) for n in notes] == [(request["id"], "partially_approved")]
    assert client.get(f"/v1/provider/notifications?after_id={notes[-1]['id']}", headers=PORTLAND_OFFICE).json() == []
    assert client.get("/v1/provider/notifications", headers=HONOLULU_OFFICE).json() == []


def test_concurrent_claim_next_never_hands_out_the_same_request(client, clock):
    from concurrent.futures import ThreadPoolExecutor

    from app.auth import Principal
    from app.db import SessionLocal
    from app.models import Role
    from app.services import review

    for _ in range(5):
        submit(client)
    nurse = Principal(user_id=s.USER_NURSE_CHEN, role=Role.REVIEWER)

    def grab(_):
        with SessionLocal() as session:
            request = review.claim_next(session, nurse, clock)
            return request.id if request else None

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(grab, range(8)))
    claimed = [r for r in results if r is not None]
    assert len(claimed) == 5 and len(set(claimed)) == 5
