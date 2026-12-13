"""Control characters are rejected as bad input (422), never reach the database as a 500,
and request data never appears in logged database errors."""

import json
import logging

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.api.dependencies import get_request_reader
from app.db import DbSession, engine
from app.main import app
from tests.helpers import ADMIN, NURSE, PORTLAND_OFFICE, SUBMISSIONS, claim, error_codes, submission, submit


def post(client, **overrides):
    return client.post(SUBMISSIONS, json=submission(**overrides), headers=PORTLAND_OFFICE)


@pytest.mark.parametrize(
    ("overrides", "field"),
    [
        ({"clinical_note": "Failed therapy.\x00 Patient MRN 4471"}, "clinical_note"),
        ({"member_number": "M100001\x00"}, "member_number"),
        ({"diagnosis_code": "M17.\x0011"}, "diagnosis_code"),
        ({"service_lines": [{"code": "2744\x007", "units": 1}]}, "service_lines[0].code"),
        ({"clinical_note": "escape \x1b[31m"}, "clinical_note"),
    ],
)
def test_control_characters_in_a_submission_are_a_422_naming_the_field(client, overrides, field):
    response = post(client, **overrides)
    assert response.status_code == 422, response.text
    assert error_codes(response) == [(field, "control_character")]


def test_a_lone_surrogate_is_a_422(client):
    # Valid JSON ("\\ud800" escape) but not encodable as UTF-8, so the database can't store it.
    body = json.dumps(submission(clinical_note="lone surrogate \ud800"))
    response = client.post(
        SUBMISSIONS, content=body, headers=PORTLAND_OFFICE | {"Content-Type": "application/json"}
    )
    assert response.status_code == 422
    assert error_codes(response) == [("clinical_note", "control_character")]


def test_line_breaks_and_tabs_are_fine_in_a_clinical_note(client):
    assert post(client, clinical_note="Line one\r\nLine two\n\tindented").status_code == 201


def test_a_control_character_in_a_denial_reason_is_a_422(client):
    pa_request = claim(client, submit(client)["id"])
    decisions = [
        {"service_line_id": line["id"], "outcome": "denied", "denial_reason": "Not necessary\x00"}
        for line in pa_request["service_lines"]
    ]
    response = client.post(
        f"/v1/reviewer/prior-auth-requests/{pa_request['id']}/decision",
        json={"decisions": decisions},
        headers=NURSE,
    )
    assert response.status_code == 422
    assert error_codes(response) == [
        ("decisions[0].denial_reason", "control_character"),
        ("decisions[1].denial_reason", "control_character"),
    ]


def test_a_control_character_in_a_search_filter_is_a_422(client):
    response = client.get(
        "/v1/admin/submission-attempts", params={"correlation_id": "abc\x00"}, headers=ADMIN
    )
    assert response.status_code == 422
    assert error_codes(response) == [("correlation_id", "control_character")]


def test_a_rejected_note_never_appears_in_the_logs(client, caplog):
    with caplog.at_level(logging.DEBUG):
        post(client, clinical_note="Patient MRN 4471\x00")
    assert "4471" not in caplog.text


def test_bound_values_are_hidden_from_database_errors():
    with pytest.raises(DBAPIError) as raised, engine.connect() as connection:
        connection.execute(text("SELECT CAST(:note AS integer)"), {"note": "x"})
    assert "SQL parameters hidden" in str(raised.value)


def test_an_unexpected_database_error_is_logged_without_the_value_it_quotes(client, caplog):
    """PostgreSQL's message quotes the bad value; the log keeps the SQLSTATE and the
    statement, which are enough to find the bug, and drops the message."""

    def reader_hitting_a_database_bug(session: DbSession):
        with session.begin():
            session.execute(text("SELECT CAST(:note AS integer)"), {"note": "Patient MRN 4471"})

    app.dependency_overrides[get_request_reader] = reader_hitting_a_database_bug
    with caplog.at_level(logging.INFO):
        response = client.get("/v1/provider/prior-auth-requests", headers=PORTLAND_OFFICE)
    assert response.status_code == 500 and response.json()["error"]["code"] == "internal_error"
    assert "4471" not in caplog.text
    record = next(r for r in caplog.records if r.getMessage() == "unhandled database error")
    assert record.sqlstate == "22P02" and "CAST" in record.statement
