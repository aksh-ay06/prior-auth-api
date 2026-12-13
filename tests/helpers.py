from datetime import date, timedelta

from app import seed as s
from app.db import SessionLocal
from app.models import PriorAuthRequest, Role
from tests.conftest import auth

PORTLAND_OFFICE = auth(s.USER_PORTLAND_OFFICE, Role.PROVIDER_OFFICE)
HONOLULU_OFFICE = auth(s.USER_HONOLULU_OFFICE, Role.PROVIDER_OFFICE)
CHICAGO_OFFICE = auth(s.USER_CHICAGO_OFFICE, Role.PROVIDER_OFFICE)
MEMBER_ALEX = auth(s.USER_ALEX, Role.MEMBER)
MEMBER_JORDAN = auth(s.USER_JORDAN, Role.MEMBER)
NURSE = auth(s.USER_NURSE_CHEN, Role.REVIEWER)
DR_KEALOHA = auth(s.USER_DR_KEALOHA, Role.REVIEWER)  # treats patients at the Honolulu practice
ADMIN = auth(s.USER_ADMIN, Role.ADMIN)

SUBMISSIONS = "/v1/provider/prior-auth-requests"
DEFAULT_DENIAL_REASON = "Not medically necessary per policy 12.3."


def submission(**overrides) -> dict:
    body = {
        "member_number": "M100001",  # Alex, linked to Portland
        "diagnosis_code": "M17.11",
        "date_of_service": "2026-07-01",
        "service_lines": [{"code": "27447", "units": 1}, {"code": "E0601", "units": 2}],
        "clinical_note": "Failed 6 months of conservative therapy.",
    }
    return body | overrides


def nth_day(n: int) -> str:
    """A distinct valid date of service (day 0 is the default). The same member, date and
    procedure can only be requested once, so tests that need several requests vary the date."""
    return (date(2026, 7, 1) + timedelta(days=n)).isoformat()


def submit(client, headers=PORTLAND_OFFICE, **overrides) -> dict:
    response = client.post(SUBMISSIONS, json=submission(**overrides), headers=headers)
    assert response.status_code == 201, response.text
    return response.json()


def claim(client, request_id, headers=NURSE) -> dict:
    response = client.post(f"/v1/reviewer/prior-auth-requests/{request_id}/claim", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def decide(client, pa_request: dict, outcomes: list[str], headers=NURSE, denial_reason=DEFAULT_DENIAL_REASON):
    decisions = []
    for line, outcome in zip(pa_request["service_lines"], outcomes, strict=True):
        decision = {"service_line_id": line["id"], "outcome": outcome}
        if outcome == "denied":
            decision["denial_reason"] = denial_reason
        decisions.append(decision)
    return client.post(
        f"/v1/reviewer/prior-auth-requests/{pa_request['id']}/decision",
        json={"decisions": decisions},
        headers=headers,
    )


def error_codes(response) -> list[tuple[str, str]]:
    return [(detail["field"], detail["code"]) for detail in response.json()["error"]["details"]]


def current_version(request_id) -> int:
    """Read straight from the database, so tests don't add `viewed` events to the audit trail."""
    with SessionLocal() as session:
        return session.get_one(PriorAuthRequest, request_id).version


def assign(client, request_id, reviewer_user_id, headers=ADMIN, version: int | None = None):
    """Admin reassignment (or return to the queue, with None), sending the current version."""
    version = current_version(request_id) if version is None else version
    return client.put(
        f"/v1/admin/prior-auth-requests/{request_id}/assignment",
        json={"reviewer_user_id": str(reviewer_user_id) if reviewer_user_id else None},
        headers=headers | {"If-Match": f'"{version}"'},
    )
