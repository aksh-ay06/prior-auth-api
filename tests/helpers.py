from app import seed as s
from app.models import Role
from tests.conftest import auth

PORTLAND_OFFICE = auth(s.USER_PORTLAND_OFFICE, Role.PROVIDER_OFFICE)
HONOLULU_OFFICE = auth(s.USER_HONOLULU_OFFICE, Role.PROVIDER_OFFICE)
CHICAGO_OFFICE = auth(s.USER_CHICAGO_OFFICE, Role.PROVIDER_OFFICE)
MEMBER_ALEX = auth(s.USER_ALEX, Role.MEMBER)
MEMBER_JORDAN = auth(s.USER_JORDAN, Role.MEMBER)
NURSE = auth(s.USER_NURSE_CHEN, Role.REVIEWER)
DR_KEALOHA = auth(s.USER_DR_KEALOHA, Role.REVIEWER)  # treats patients at the Honolulu practice
ADMIN = auth(s.USER_ADMIN, Role.ADMIN)


def submission(**overrides) -> dict:
    body = {
        "member_number": "M100001",  # Alex, linked to Portland
        "diagnosis_code": "M17.11",
        "date_of_service": "2026-07-01",
        "service_lines": [{"code": "27447", "units": 1}, {"code": "E0601", "units": 2}],
        "clinical_note": "Failed 6 months of conservative therapy.",
    }
    body.update(overrides)
    return body


def submit(client, headers=PORTLAND_OFFICE, **overrides) -> dict:
    r = client.post("/v1/provider/prior-auth-requests", json=submission(**overrides), headers=headers)
    assert r.status_code == 201, r.text
    return r.json()


def claim(client, request_id, headers=NURSE) -> dict:
    r = client.post(f"/v1/reviewer/prior-auth-requests/{request_id}/claim", headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


def decide(client, request: dict, outcomes: list[str], headers=NURSE):
    decisions = [
        {
            "service_line_id": line["id"],
            "outcome": outcome,
            **({"denial_reason": "Not medically necessary per policy 12.3."} if outcome == "denied" else {}),
        }
        for line, outcome in zip(request["service_lines"], outcomes, strict=True)
    ]
    return client.post(
        f"/v1/reviewer/prior-auth-requests/{request['id']}/decision",
        json={"decisions": decisions},
        headers=headers,
    )


def error_codes(response) -> list[tuple[str, str]]:
    return [(d["field"], d["code"]) for d in response.json()["error"]["details"]]
