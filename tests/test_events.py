import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import select

from app.models import Account
from app.schemas import EventCreate, EventPatch
from tests.google_stub import ALL_DAY, TIMED, event, google_resource


@pytest.mark.parametrize(
    "body",
    [
        {**TIMED, "summary": " "},
        {**TIMED, "start": {"dateTime": "2027-04-21T10:00:00"}},
        {**TIMED, "end": TIMED["start"]},
        {**TIMED, "end": ALL_DAY["end"]},
        {**TIMED, "end": {**TIMED["end"], "timeZone": "Invalid/Zone"}},
        {**ALL_DAY, "end": {"date": "2027-04-30"}},
        {**ALL_DAY, "id": "unexpected"},
    ],
)
def test_invalid_create(body):
    with pytest.raises(ValidationError):
        EventCreate.model_validate(body)


@pytest.mark.parametrize("body", [{}, {"start": None}, {"summary": None}, {"wrong": "key"}])
def test_invalid_patch(body):
    with pytest.raises(ValidationError):
        EventPatch.model_validate(body)


def test_authentication_and_expiry(client, google, sessions):
    assert client.get("/health").status_code == 200
    assert client.get("/events").status_code == 401
    assert client.get("/auth/google/callback?code=abc").status_code == 400
    client.get("/auth/google", follow_redirects=False)
    assert client.get("/auth/google/callback?state=bad&code=abc").status_code == 400
    token = google.login(client)
    with sessions.begin() as db:
        account = db.scalar(select(Account))
        assert b"refresh" not in account.encrypted_refresh_token
        assert b"google-token" not in account.encrypted_access_token
        assert token.encode() != account.api_token_hash
        account.api_token_expires_at = datetime.now(UTC) - timedelta(seconds=1)
    assert client.get("/events").status_code == 401


@pytest.mark.parametrize("body", [TIMED, ALL_DAY])
def test_round_trip(api, google, body):
    key = uuid4()
    created = api.post("/events", json=body, headers={"Idempotency-Key": str(key)})
    assert created.status_code == 201, created.text
    assert created.json()["id"] == key.hex
    assert json.loads(google.requests[-1].content) == {**body, "id": key.hex}
    path = f"/events/{key.hex}"
    assert api.get(path).json() == created.json()
    assert api.get("/events").json() == [created.json()]
    assert len(google.requests) == 1

    updated = event(
        key.hex, **{**body, "summary": "Updated"}, etag='"2"', reminders={"useDefault": True}
    )
    google.replies.append(httpx.Response(200, json=updated))
    result = api.patch(path, json={"summary": "Updated", "description": None})
    assert result.status_code == 200
    assert google_resource(api.get(path).json()) == updated
    req = google.requests[-1]
    assert req.method == "PATCH"
    assert req.url.path.endswith("/" + key.hex)
    assert req.headers["If-Match"] == '"1"'
    assert json.loads(req.content) == {"summary": "Updated", "description": None}

    assert api.delete(path, headers={"If-Match": '"1"'}).status_code == 412
    assert api.delete(path).status_code == 204
    assert google.requests[-1].method == "DELETE"
    assert google.requests[-1].headers["If-Match"] == '"2"'
    assert api.get(path).status_code == 404
    assert api.get("/events").json() == []


def test_conflict_and_google_failures(api, google):
    google.fail(500)
    response = api.post("/events", json=TIMED)
    assert response.status_code == 502
    assert "private" not in response.text
    assert api.get("/events").json() == []

    created = api.post("/events", json=TIMED).json()
    path = "/events/" + created["id"]
    assert api.patch(path, json={"end": TIMED["start"]}).status_code == 422
    google.fail(412)
    assert api.patch(path, json={"summary": "Conflict"}).status_code == 412
    google.fail(403)
    assert api.delete(path).status_code == 403
    assert api.get(path).json() == created
    google.fail(410)
    assert api.delete(path).status_code == 204
    assert api.get(path).status_code == 404


def test_create_cannot_overwrite_an_unrelated_event(api, google):
    original = api.post("/events", json=TIMED).json()
    wrong_event = event(original["id"], summary="Unrelated response")
    google.replies.append(httpx.Response(200, json=wrong_event))

    assert api.post("/events", json=ALL_DAY).status_code == 502
    assert api.get("/events").json() == [original]


def test_update_rejects_unexpected_cancellation(api, google):
    original = api.post("/events", json=TIMED).json()
    path = "/events/" + original["id"]
    cancelled = {"id": original["id"], "status": "cancelled"}
    google.replies.append(httpx.Response(200, json=cancelled))

    assert api.patch(path, json={"summary": "New title"}).status_code == 502
    assert api.get(path).json() == original


@pytest.mark.parametrize(
    ("errors", "expected"),
    [
        (None, 403),
        (["invalid"], 403),
        ([{"reason": ["invalid"]}], 403),
        ([None, {"reason": "userRateLimitExceeded"}], 429),
        ([{"reason": "quotaExceeded"}], 429),
    ],
)
def test_google_permission_errors_are_sanitized(api, google, errors, expected):
    response = {"error": {"message": "private data", "errors": errors}}
    google.replies.append(httpx.Response(403, json=response))
    result = api.post("/events", json=TIMED)
    assert result.status_code == expected
    assert "private data" not in result.text
    assert api.get("/events").json() == []


def test_account_isolation_and_disconnect(api, google):
    alice = api.headers["Authorization"]
    google.page(event("shared"))
    assert api.post("/sync").is_success
    google.subject = "bob"
    google.login(api)
    assert api.get("/events/shared").status_code == 404
    assert api.delete("/events/shared").status_code == 404
    google.page(event("shared", summary="Bob"))
    assert api.post("/sync").is_success
    assert api.get("/events/shared").json()["summary"] == "Bob"
    assert api.delete("/auth/connection").status_code == 204
    assert api.get("/events").status_code == 401
    api.headers["Authorization"] = alice
    assert google_resource(api.get("/events/shared").json()) == event("shared")


def test_without_google_credentials_only_local_features_start(settings):
    from fastapi.testclient import TestClient

    from app.main import create_app

    settings.google_client_id = ""
    with TestClient(create_app(settings)) as client:
        assert client.get("/docs").is_success
        assert client.get("/health").json() == {
            "status": "degraded",
            "database": "ok",
            "google": "credentials missing",
        }
        assert client.get("/auth/google", follow_redirects=False).status_code == 503
        assert client.get("/events").status_code == 401


def test_list_can_return_all_events_or_one_page(api, google):
    items = [event(f"event{i:03d}") for i in range(135)]
    google.page(*items)
    assert api.post("/sync").is_success
    assert google_resource(api.get("/events").json()) == items
    assert google_resource(api.get("/events?limit=20&offset=100").json()) == items[100:120]


def test_local_uuid_maps_to_google_id_and_is_private(api, google):
    first = api.post("/events", json=TIMED).json()
    local_path = "/events/" + first["local_id"]
    assert api.get(local_path).json() == first
    assert "local_id" not in json.loads(google.requests[-1].content)
    changed = event(first["id"], summary="Moved", etag='"2"')
    google.replies.append(httpx.Response(200, json=changed))
    assert api.patch(local_path, json={"summary": "Moved"}).json() == {
        **changed,
        "local_id": first["local_id"],
    }
    assert google.requests[-1].url.path.endswith("/" + first["id"])
    assert google_resource(api.get("/events/" + first["id"]).json()) == changed
    alice = api.headers["Authorization"]
    google.subject = "bob"
    google.login(api)
    google.page(event(first["id"]))
    assert api.post("/sync").is_success
    assert api.get("/events/" + first["id"]).json()["local_id"] != first["local_id"]
    assert api.get(local_path).status_code == 404
    assert api.delete(local_path).status_code == 404
    api.headers["Authorization"] = alice
    assert api.delete(local_path).status_code == 204
    assert google.requests[-1].url.path.endswith("/" + first["id"])
    assert api.get("/events/" + first["id"]).status_code == 404
