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


def member_view(client, request_id: str):
    return client.get(f"/v1/member/prior-auth-requests/{request_id}", headers=MEMBER_ALEX)


def partially_decided_request(client) -> dict:
    pa_request = claim(client, submit(client)["id"])
    decide(client, pa_request, ["approved", "denied"])
    return pa_request


# --- Members --------------------------------------------------------------------------------


def test_member_sees_the_outcome_of_each_procedure(client):
    pa_request = partially_decided_request(client)
    body = member_view(client, pa_request["id"]).json()
    assert body["status"] == "partially_approved"
    assert [(p["code"], p["status"]) for p in body["procedures"]] == [
        ("27447", "approved"),
        ("E0601", "denied"),
    ]


@pytest.mark.parametrize(
    "internal_text",
    ["clinical", "conservative therapy", "reason", "medically necessary", "reviewer", "diagnosis"],
)
def test_member_never_sees_notes_or_reviewer_reasoning(client, internal_text):
    pa_request = partially_decided_request(client)
    assert internal_text not in member_view(client, pa_request["id"]).text.lower()


def test_member_lists_only_their_own_requests(client):
    pa_request = submit(client)
    listed = client.get("/v1/member/prior-auth-requests", headers=MEMBER_ALEX).json()
    assert [item["id"] for item in listed] == [pa_request["id"]]


def test_member_sees_pending_not_internal_workflow_states(client):
    pa_request = claim(client, submit(client)["id"])
    body = member_view(client, pa_request["id"]).json()
    assert body["status"] == "pending"
    assert {p["status"] for p in body["procedures"]} == {"pending"}


# --- Scoping --------------------------------------------------------------------------------


def test_another_members_request_looks_like_it_doesnt_exist(client):
    pa_request = submit(client)
    assert (
        client.get(f"/v1/member/prior-auth-requests/{pa_request['id']}", headers=MEMBER_JORDAN).status_code
        == 404
    )


def test_another_practices_request_looks_like_it_doesnt_exist(client):
    pa_request = submit(client)
    assert (
        client.get(f"/v1/provider/prior-auth-requests/{pa_request['id']}", headers=CHICAGO_OFFICE).status_code
        == 404
    )
    assert client.get("/v1/provider/prior-auth-requests", headers=CHICAGO_OFFICE).json() == []


def test_office_sees_its_own_requests(client):
    pa_request = submit(client)
    assert (
        client.get(
            f"/v1/provider/prior-auth-requests/{pa_request['id']}", headers=PORTLAND_OFFICE
        ).status_code
        == 200
    )


def test_office_sees_denial_reasons(client):
    pa_request = partially_decided_request(client)
    body = client.get(f"/v1/provider/prior-auth-requests/{pa_request['id']}", headers=PORTLAND_OFFICE).json()
    assert body["service_lines"][1]["denial_reason"].startswith("Not medically necessary")


@pytest.mark.parametrize(
    ("path", "headers"),
    [
        ("/v1/admin/prior-auth-requests", NURSE),
        ("/v1/reviewer/queue", PORTLAND_OFFICE),
        ("/v1/member/prior-auth-requests", ADMIN),
    ],
    ids=["reviewer->admin", "office->reviewer", "admin->member"],
)
def test_roles_cannot_use_each_others_endpoints(client, path, headers):
    assert client.get(path, headers=headers).status_code == 403


# --- Audit trail ----------------------------------------------------------------------------


def test_audit_trail_shows_every_step(client):
    pa_request = submit(client)
    claim(client, pa_request["id"])
    client.put(
        f"/v1/admin/prior-auth-requests/{pa_request['id']}/assignment",
        json={"reviewer_user_id": None},
        headers=ADMIN,
    )
    pa_request = claim(client, pa_request["id"])
    decide(client, pa_request, ["approved", "approved"])
    member_view(client, pa_request["id"])

    trail = client.get(f"/v1/admin/prior-auth-requests/{pa_request['id']}/audit-trail", headers=ADMIN).json()
    assert [(e["action"], e["actor_display_name"]) for e in trail] == [
        ("request.submitted", "Portland Family Medicine front desk"),
        ("request.claimed", "Riley Chen, RN"),
        ("request.returned_to_queue", "Pat Quinn (UM Operations)"),
        ("request.claimed", "Riley Chen, RN"),
        ("request.decided", "Riley Chen, RN"),
        ("request.viewed", "Alex Rivera"),
        ("request.viewed", "Pat Quinn (UM Operations)"),  # the admin pulling this trail
    ]


def test_every_audit_event_has_a_time_and_correlation_id(client):
    pa_request = partially_decided_request(client)
    trail = client.get(f"/v1/admin/prior-auth-requests/{pa_request['id']}/audit-trail", headers=ADMIN).json()
    assert all(event["occurred_at"] and event["correlation_id"] for event in trail)


# --- Database-level guarantees: hold even if application code has a bug ----------------


def execute_sql(statement: str, **params) -> None:
    with engine.begin() as connection:
        connection.execute(text(statement), params)


def test_database_rejects_a_decision_without_a_decider(client):
    pa_request = claim(client, submit(client)["id"])
    with pytest.raises(IntegrityError, match="decision_is_attributed"):
        execute_sql("UPDATE prior_auth_requests SET status = 'approved' WHERE id = :id", id=pa_request["id"])


def test_database_rejects_a_denial_without_a_reason(client):
    pa_request = claim(client, submit(client)["id"])
    with pytest.raises(IntegrityError, match="denial_has_reason"):
        execute_sql(
            "UPDATE service_lines SET outcome = 'denied', decided_by_user_id = :user_id, decided_at = now() "
            "WHERE request_id = :id",
            id=pa_request["id"],
            user_id=str(s.USER_NURSE_CHEN),
        )


def test_database_rejects_changes_to_a_decided_request(client):
    pa_request = partially_decided_request(client)
    with pytest.raises(DBAPIError, match="is decided and cannot change"):
        execute_sql("UPDATE prior_auth_requests SET status = 'denied' WHERE id = :id", id=pa_request["id"])


def test_database_rejects_changes_to_a_decided_line(client):
    pa_request = partially_decided_request(client)
    with pytest.raises(DBAPIError, match="is decided and cannot change"):
        execute_sql(
            "UPDATE service_lines SET denial_reason = NULL, outcome = 'approved' WHERE request_id = :id",
            id=pa_request["id"],
        )


@pytest.mark.parametrize(
    "statement",
    [
        "DELETE FROM audit_events WHERE request_id = :id",
        "UPDATE audit_events SET actor_role = 'admin' WHERE request_id = :id",
    ],
    ids=["delete", "update"],
)
def test_audit_events_are_append_only(client, statement):
    pa_request = submit(client)
    with pytest.raises(DBAPIError, match="append-only"):
        execute_sql(statement, id=pa_request["id"])
