"""Fault-injection tests: each one breaks something on purpose and checks the service degrades
the way we intend (fails fast, says so in the standard shape, recovers, loses nothing).

Steady-state hypothesis: offices can submit and track requests, reviewers can drain the queue,
and every response carries a correlation ID. Each test perturbs one dependency and verifies the
blast radius stays as small as designed."""

import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import event, text
from sqlalchemy.exc import InvalidRequestError, OperationalError
from sqlalchemy.orm import sessionmaker

from app import seed as s
from app.api.dependencies import get_attempt_log, get_request_reader
from app.db import SessionLocal, build_engine, engine, get_session
from app.main import app
from app.services.attempts import AttemptLog
from tests.helpers import NURSE, PORTLAND_OFFICE, SUBMISSIONS, claim, error_codes, nth_day, submission, submit

UNREACHABLE = build_engine("postgresql+psycopg://nobody:nothing@127.0.0.1:1/nowhere")
UnreachableSession = sessionmaker(bind=UNREACHABLE)


@pytest.fixture
def database_outage():
    """Every request-scoped session points at a database that refuses connections."""

    def unreachable_session():
        session = UnreachableSession()
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_session] = unreachable_session
    yield
    del app.dependency_overrides[get_session]


# --- Database outage ------------------------------------------------------------------------


def test_liveness_stays_up_during_a_database_outage(client, database_outage):
    assert client.get("/healthz").status_code == 200


def test_readiness_fails_during_a_database_outage(client, database_outage):
    response = client.get("/readyz")
    assert response.status_code == 503 and response.json()["database"] == "unreachable"


def test_outage_returns_a_retryable_503_in_the_standard_shape(client, database_outage):
    response = client.get("/v1/provider/prior-auth-requests", headers=PORTLAND_OFFICE)
    assert response.status_code == 503
    assert response.headers["Retry-After"] == "2"
    assert response.json()["error"]["code"] == "temporarily_unavailable"
    assert response.json()["error"]["correlation_id"] == response.headers["X-Correlation-ID"]


# --- Contention -----------------------------------------------------------------------------


def test_a_held_row_lock_fails_fast_instead_of_hanging(client):
    pa_request = submit(client)
    with engine.connect() as other_transaction:
        other_transaction.execute(
            text("SELECT 1 FROM prior_auth_requests WHERE id = :id FOR UPDATE"), {"id": pa_request["id"]}
        )
        started = time.monotonic()
        response = client.post(f"/v1/reviewer/prior-auth-requests/{pa_request['id']}/claim", headers=NURSE)
        elapsed = time.monotonic() - started
        other_transaction.rollback()

    assert response.status_code == 503 and response.json()["error"]["code"] == "temporarily_unavailable"
    assert elapsed < 3  # bounded by lock_timeout (500 ms in tests), not by the other transaction


def test_the_request_can_be_claimed_once_the_lock_is_released(client):
    pa_request = submit(client)
    with engine.connect() as other_transaction:
        other_transaction.execute(
            text("SELECT 1 FROM prior_auth_requests WHERE id = :id FOR UPDATE"), {"id": pa_request["id"]}
        )
        client.post(f"/v1/reviewer/prior-auth-requests/{pa_request['id']}/claim", headers=NURSE)
        other_transaction.rollback()
    assert claim(client, pa_request["id"])["status"] == "in_review"


# --- Partial failures -----------------------------------------------------------------------


class UnwritableAttemptLog(AttemptLog):
    def stage_rejected(self, *_):
        raise OperationalError("INSERT INTO submission_attempts ...", {}, Exception("disk full"))


def test_support_log_outage_does_not_mask_the_offices_rejection(client, clock):
    app.dependency_overrides[get_attempt_log] = lambda: UnwritableAttemptLog(None, clock)
    response = client.post(
        SUBMISSIONS, json=submission(date_of_service="2020-01-01"), headers=PORTLAND_OFFICE
    )
    assert response.status_code == 422
    assert error_codes(response) == [("date_of_service", "date_of_service_in_past")]


def test_an_unexpected_error_still_returns_the_envelope_and_correlation_id(client):
    def broken_reader():
        raise RuntimeError("simulated bug")

    app.dependency_overrides[get_request_reader] = broken_reader
    response = client.get("/v1/provider/prior-auth-requests", headers=PORTLAND_OFFICE)
    assert response.status_code == 500
    assert response.json()["error"]["code"] == "internal_error"
    assert response.json()["error"]["correlation_id"] == response.headers["X-Correlation-ID"]


def test_oversized_bodies_are_refused_before_being_read(client):
    response = client.post(
        SUBMISSIONS,
        content=b"x" * 1_000_001,
        headers=PORTLAND_OFFICE | {"Content-Type": "application/json"},
    )
    assert response.status_code == 413 and response.json()["error"]["code"] == "payload_too_large"


# --- Derived data: the notification outbox --------------------------------------------------


def _insert_notification(connection, request_id: str) -> int:
    return connection.execute(
        text(
            "INSERT INTO notifications (created_at, practice_id, request_id, event_type, payload) "
            "VALUES (now(), :practice_id, :request_id, 'request.decided', "
            '\'{"status": "approved"}\'::jsonb) '
            "RETURNING id"
        ),
        {"practice_id": str(s.PORTLAND), "request_id": request_id},
    ).scalar_one()


def _poll(client, cursor: str | None) -> dict:
    query = f"?cursor={cursor}" if cursor else ""
    return client.get(f"/v1/provider/notifications{query}", headers=PORTLAND_OFFICE).json()


def test_events_committed_out_of_order_are_never_skipped(client):
    """Transaction A takes the lower id but commits last. A poller keyed on id alone would
    read B, advance past A's id, and never deliver A."""
    request_id = submit(client)["id"]
    with engine.connect() as slow, engine.connect() as fast:
        slow_id = _insert_notification(slow, request_id)  # lower id, still uncommitted
        fast_id = _insert_notification(fast, request_id)
        fast.commit()
        assert slow_id < fast_id

        while_slow_is_open = _poll(client, cursor=None)
        slow.commit()

    after_slow_commits = _poll(client, cursor=while_slow_is_open["next_cursor"])
    delivered = [n["id"] for n in while_slow_is_open["notifications"] + after_slow_commits["notifications"]]
    assert sorted(delivered) == [slow_id, fast_id]


# --- Performance under growth ---------------------------------------------------------------


def _statements_to_list_requests(client) -> int:
    count = 0

    def count_statement(*_):
        nonlocal count
        count += 1

    event.listen(engine, "before_cursor_execute", count_statement)
    try:
        client.get("/v1/provider/prior-auth-requests", headers=PORTLAND_OFFICE)
    finally:
        event.remove(engine, "before_cursor_execute", count_statement)
    return count


def test_listing_requests_costs_the_same_number_of_queries_for_any_page_size(client):
    submit(client)
    with_one = _statements_to_list_requests(client)
    for day in range(1, 5):
        submit(client, date_of_service=nth_day(day))
    assert _statements_to_list_requests(client) == with_one


# --- Deploys --------------------------------------------------------------------------------


def test_concurrent_seeders_seed_exactly_once(client):
    with engine.begin() as connection:
        connection.execute(text("TRUNCATE practices, members, clinicians, users RESTART IDENTITY CASCADE"))

    def run_seed(_):
        with SessionLocal() as session:
            return s.seed(session)

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(run_seed, range(4)))
    assert sorted(results) == [False, False, False, True]


# --- Transactions are explicit --------------------------------------------------------------


def test_a_request_session_cannot_touch_the_database_outside_an_explicit_transaction():
    """Endpoints must open `with session.begin():`, so the commit point is always in view."""
    session = next(get_session())
    with pytest.raises(InvalidRequestError):
        session.execute(text("SELECT 1"))
    session.close()


def test_a_rejected_submission_leaves_nothing_behind_but_its_support_record(client):
    submit(client)
    with engine.connect() as connection:
        requests_before = connection.scalar(text("SELECT count(*) FROM prior_auth_requests"))
        audit_before = connection.scalar(text("SELECT count(*) FROM audit_events"))
    response = client.post(SUBMISSIONS, json=submission(), headers=PORTLAND_OFFICE)  # a duplicate
    assert response.status_code == 409
    with engine.connect() as connection:
        assert connection.scalar(text("SELECT count(*) FROM prior_auth_requests")) == requests_before
        assert connection.scalar(text("SELECT count(*) FROM audit_events")) == audit_before
        outcomes = connection.scalars(text("SELECT outcome FROM submission_attempts ORDER BY id")).all()
    assert outcomes == ["accepted", "rejected"]
