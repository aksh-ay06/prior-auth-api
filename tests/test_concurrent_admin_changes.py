"""Admins act on the version of a request they loaded (If-Match); stale views are refused."""

from app import seed as s
from tests.helpers import ADMIN, assign, claim, submit


def admin_view(client, request_id):
    return client.get(f"/v1/admin/prior-auth-requests/{request_id}", headers=ADMIN)


def test_the_admin_view_carries_the_version_as_an_etag(client):
    pa_request = claim(client, submit(client)["id"])
    response = admin_view(client, pa_request["id"])
    assert response.headers["ETag"] == f'"{response.json()["version"]}"'


def test_every_change_to_a_request_bumps_its_version(client):
    pa_request = submit(client)
    before_claim = admin_view(client, pa_request["id"]).json()["version"]
    claim(client, pa_request["id"])
    assert admin_view(client, pa_request["id"]).json()["version"] == before_claim + 1


def test_the_second_of_two_admins_working_from_the_same_view_is_refused(client):
    pa_request = claim(client, submit(client)["id"])
    seen = admin_view(client, pa_request["id"]).json()["version"]

    first = assign(client, pa_request["id"], s.USER_DR_KEALOHA, version=seen)
    second = assign(client, pa_request["id"], None, version=seen)

    assert first.status_code == 200
    assert second.status_code == 412 and second.json()["error"]["code"] == "stale_version"
    current = admin_view(client, pa_request["id"]).json()
    assert (current["status"], current["assigned_reviewer_user_id"]) == ("in_review", str(s.USER_DR_KEALOHA))


def test_a_reassignment_returns_the_new_etag_to_chain_the_next_change(client):
    pa_request = claim(client, submit(client)["id"])
    first = assign(client, pa_request["id"], s.USER_DR_KEALOHA)
    following = assign(client, pa_request["id"], None, version=int(first.headers["ETag"].strip('"')))
    assert following.status_code == 200 and following.json()["status"] == "pending_review"


def test_a_claim_made_after_the_admin_loaded_the_request_makes_their_view_stale(client):
    pa_request = submit(client)
    seen = admin_view(client, pa_request["id"]).json()["version"]
    claim(client, pa_request["id"])
    assert assign(client, pa_request["id"], s.USER_DR_KEALOHA, version=seen).status_code == 412


def test_a_reassignment_without_if_match_is_refused(client):
    pa_request = claim(client, submit(client)["id"])
    response = client.put(
        f"/v1/admin/prior-auth-requests/{pa_request['id']}/assignment",
        json={"reviewer_user_id": None},
        headers=ADMIN,
    )
    assert response.status_code == 428 and response.json()["error"]["code"] == "precondition_required"


def test_a_malformed_if_match_is_a_422(client):
    pa_request = claim(client, submit(client)["id"])
    response = client.put(
        f"/v1/admin/prior-auth-requests/{pa_request['id']}/assignment",
        json={"reviewer_user_id": None},
        headers=ADMIN | {"If-Match": "*"},
    )
    assert response.status_code == 422
