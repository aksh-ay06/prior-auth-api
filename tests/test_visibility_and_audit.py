import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError

from app import seed as s
from app.db import engine
from tests.helpers import (
    ADMIN,
    CHICAGO_OFFICE,
    MEMBER_ALEX,
    MEMBER_JORDAN,
    NURSE,
    PORTLAND_OFFICE,
    claim,
    decide,
    submit,
)


def test_member_sees_outcomes_but_never_notes_or_reasoning(client):
    request = claim(client, submit(client)["id"])
    decide(client, request, ["approved", "denied"])

    r = client.get(f"/v1/member/prior-auth-requests/{request['id']}", headers=MEMBER_ALEX)
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "partially_approved"
    assert [(p["code"], p["status"]) for p in body["procedures"]] == [("27447", "approved"), ("E0601", "denied")]
    raw = r.text.lower()
    for leaked in ("clinical", "conservative therapy", "reason", "medically necessary", "reviewer", "diagnosis"):
        assert leaked not in raw

    assert [x["id"] for x in client.get("/v1/member/prior-auth-requests", headers=MEMBER_ALEX).json()] == [request["id"]]


def test_member_sees_pending_not_internal_workflow_states(client):
    request = claim(client, submit(client)["id"])
    body = client.get(f"/v1/member/prior-auth-requests/{request['id']}", headers=MEMBER_ALEX).json()
    assert body["status"] == "pending"
    assert {p["status"] for p in body["procedures"]} == {"pending"}


def test_requests_outside_your_scope_look_like_they_dont_exist(client):
    request = submit(client)
    assert client.get(f"/v1/member/prior-auth-requests/{request['id']}", headers=MEMBER_JORDAN).status_code == 404
    assert client.get(f"/v1/provider/prior-auth-requests/{request['id']}", headers=CHICAGO_OFFICE).status_code == 404
    assert client.get("/v1/provider/prior-auth-requests", headers=CHICAGO_OFFICE).json() == []
    assert client.get(f"/v1/provider/prior-auth-requests/{request['id']}", headers=PORTLAND_OFFICE).status_code == 200


def test_office_sees_denial_reasons(client):
    request = claim(client, submit(client)["id"])
    decide(client, request, ["approved", "denied"])
    body = client.get(f"/v1/provider/prior-auth-requests/{request['id']}", headers=PORTLAND_OFFICE).json()
    assert body["service_lines"][1]["denial_reason"].startswith("Not medically necessary")


def test_roles_cannot_use_each_others_endpoints(client):
    assert client.get("/v1/admin/prior-auth-requests", headers=NURSE).status_code == 403
    assert client.get("/v1/reviewer/queue", headers=PORTLAND_OFFICE).status_code == 403
    assert client.get("/v1/member/prior-auth-requests", headers=ADMIN).status_code == 403


def test_audit_trail_shows_every_step(client):
    request = submit(client)
    claim(client, request["id"])
    client.put(
        f"/v1/admin/prior-auth-requests/{request['id']}/assignment",
        json={"reviewer_user_id": None},
        headers=ADMIN,
    )
    request = claim(client, request["id"])
    decide(client, request, ["approved", "approved"])
    client.get(f"/v1/member/prior-auth-requests/{request['id']}", headers=MEMBER_ALEX)

    trail = client.get(f"/v1/admin/prior-auth-requests/{request['id']}/audit-trail", headers=ADMIN).json()
    assert [(e["action"], e["actor_display_name"]) for e in trail] == [
        ("request.submitted", "Portland Family Medicine front desk"),
        ("request.claimed", "Riley Chen, RN"),
        ("request.returned_to_queue", "Pat Quinn (UM Operations)"),
        ("request.claimed", "Riley Chen, RN"),
        ("request.decided", "Riley Chen, RN"),
        ("request.viewed", "Alex Rivera"),
        ("request.viewed", "Pat Quinn (UM Operations)"),  # the admin pulling this trail
    ]
    assert all(e["occurred_at"] and e["correlation_id"] for e in trail)
    assert trail[4]["details"]["status"] == "approved"


# --- Database-level guarantees: hold even if application code has a bug ----------------


def _sql(statement: str, **params):
    with engine.begin() as conn:
        conn.execute(text(statement), params)


def test_database_rejects_a_decision_without_a_decider(client):
    request = claim(client, submit(client)["id"])
    with pytest.raises(IntegrityError, match="decision_is_attributed"):
        _sql("UPDATE prior_auth_requests SET status = 'approved' WHERE id = :id", id=request["id"])


def test_database_rejects_a_denial_without_a_reason(client):
    request = claim(client, submit(client)["id"])
    with pytest.raises(IntegrityError, match="denial_has_reason"):
        _sql(
            "UPDATE service_lines SET outcome = 'denied', decided_by_user_id = :u, decided_at = now() "
            "WHERE request_id = :id",
            id=request["id"],
            u=str(s.USER_NURSE_CHEN),
        )


def test_database_rejects_changes_to_decided_requests_and_audit_rows(client):
    request = claim(client, submit(client)["id"])
    decide(client, request, ["approved", "approved"])
    with pytest.raises(DBAPIError, match="is decided and cannot change"):
        _sql("UPDATE prior_auth_requests SET status = 'denied' WHERE id = :id", id=request["id"])
    with pytest.raises(DBAPIError, match="is decided and cannot change"):
        _sql("UPDATE service_lines SET denial_reason = 'x', outcome = 'denied' WHERE request_id = :id", id=request["id"])
    with pytest.raises(DBAPIError, match="append-only"):
        _sql("DELETE FROM audit_events WHERE request_id = :id", id=request["id"])
    with pytest.raises(DBAPIError, match="append-only"):
        _sql("UPDATE audit_events SET actor_role = 'admin' WHERE request_id = :id", id=request["id"])
