import json
from datetime import UTC, datetime, timedelta
from time import monotonic, sleep

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import literal_column, select
from sqlalchemy.orm import Session

from app.main import create_app
from app.models import Account, Event
from app.sync import process_due
from tests.google_stub import ALL_DAY, event, google_resource


def test_full_and_incremental_sync(api, google):
    google.page(event("a"), next_page="p2")
    google.page(event("b", **ALL_DAY), token="t1")
    assert api.post("/sync").status_code == 200
    assert [row["id"] for row in api.get("/events").json()] == ["a", "b"]
    assert "syncToken" not in google.requests[0].url.params
    assert google.requests[1].url.params["pageToken"] == "p2"

    updated = event("b", **ALL_DAY, etag='"2"', location="Office")
    google.page({"id": "a", "status": "cancelled"}, updated, next_page="p3")
    google.page(event("c"), token="t2")
    assert api.post("/sync").is_success
    for request in google.requests[2:]:
        assert request.url.params["syncToken"] == "t1"
        assert request.url.params["showDeleted"] == "true"
        assert request.url.params["singleEvents"] == "false"
    assert google.requests[3].url.params["pageToken"] == "p3"
    assert google_resource(api.get("/events").json()) == [updated, event("c")]
    assert google_resource(api.get("/events?offset=1&limit=1").json()) == [event("c")]
    assert api.post("/sync").is_success
    assert google.requests[-1].url.params["syncToken"] == "t2"
    assert google_resource(api.get("/events").json()) == [updated, event("c")]


def test_expired_sync_token_replaces_only_after_last_page(api, google):
    google.page(event("old"))
    assert api.post("/sync").is_success
    google.fail(410)
    google.page(event("new"), next_page="page-2")
    google.fail(500)
    assert api.post("/sync").status_code == 502
    assert google_resource(api.get("/events").json()) == [event("old")]
    status = api.get("/sync").json()
    assert status["failures"] == 1
    assert status["next_sync_at"] and status["last_error"]
    google.fail(410)
    google.page(event("new"), token="reset")
    assert api.post("/sync").is_success
    assert google.requests[-2].url.params["syncToken"] == "first"
    assert "syncToken" not in google.requests[-1].url.params
    assert google_resource(api.get("/events").json()) == [event("new")]
    assert api.get("/sync").json()["failures"] == 0


def test_incomplete_incremental_page_keeps_token(api, google):
    google.page(event("old"))
    assert api.post("/sync").is_success
    google.page({"id": "old", "status": "cancelled"}, next_page="page-2")
    google.replies.append(httpx.Response(200, json={"items": [event("new")]}))
    assert api.post("/sync").status_code == 502
    assert google_resource(api.get("/events").json()) == [event("old")]
    assert api.post("/sync").is_success
    assert google.requests[-1].url.params["syncToken"] == "first"


def test_google_401_refresh_and_revocation(api, google, sessions):
    google.fail(401)
    google.page(event("one"))
    assert api.post("/sync").is_success
    assert google.refreshes == 1
    assert google.requests[-1].headers["Authorization"] == "Bearer renewed"
    with sessions.begin() as db:
        account = db.scalar(select(Account))
        account.access_expires_at = datetime.now(UTC) - timedelta(seconds=10)
    google.revoked = True
    assert api.post("/sync").status_code == 401
    assert google.refreshes == 2
    assert api.get("/sync").json()["next_sync_at"] is None
    assert google_resource(api.get("/events").json()) == [event("one")]
    google.revoked = False
    old = api.headers["Authorization"]
    google.login(api)
    assert api.get("/sync").json()["next_sync_at"]
    assert api.get("/sync", headers={"Authorization": old}).status_code == 401


def test_worker_skips_locked_account_and_backs_off(api, google, sessions):
    worker = api.app.state
    with sessions.begin() as db:
        db.scalar(select(Account).with_for_update())
        assert not api.portal.call(process_due, worker.sessions, worker.google)
    google.fail(429)
    assert api.portal.call(process_due, worker.sessions, worker.google)
    assert not api.portal.call(process_due, worker.sessions, worker.google)
    assert len(google.requests) == 1
    assert api.get("/sync").json()["failures"] == 1


@pytest.mark.parametrize(
    ("created", "edited"),
    [
        (event("one"), event("one", summary="Edited on Google")),
        (
            event("one", recurrence=["RRULE:FREQ=DAILY;COUNT=10"]),
            event("one", recurrence=["RRULE:FREQ=WEEKLY;INTERVAL=2;COUNT=5"], etag='"2"'),
        ),
    ],
)
def test_worker_automatically_imports_edits_and_deletes(settings, google, created, edited):
    google.page(created)
    google.page(edited, token="second")
    google.page({"id": "one", "status": "cancelled"}, token="third")
    app = create_app(settings, transport=httpx.MockTransport(google))
    with TestClient(app) as client:
        google.login(client)
        for expected in ([created], [edited], []):
            deadline = monotonic() + 6
            while google_resource(client.get("/events").json()) != expected:
                assert monotonic() < deadline, client.get("/sync").json()
                sleep(0.05)
        assert google.requests[1].url.params["syncToken"] == "first"
        assert google.requests[2].url.params["syncToken"] == "second"
        assert all(request.method == "GET" for request in google.requests)


def test_cancelled_instance_is_hidden_until_series_is_deleted(api, google, sessions):
    series = event("series", recurrence=["RRULE:FREQ=WEEKLY"])
    excluded = {
        "id": "exception",
        "recurringEventId": "series",
        "originalStartTime": series["start"],
        "status": "cancelled",
    }
    google.page(series, excluded)
    assert api.post("/sync").is_success
    assert google_resource(api.get("/events").json()) == [series]
    assert api.get("/events/exception").status_code == 404
    with sessions() as db:
        assert db.scalar(select(Event.resource).where(Event.google_id == "exception")) == excluded
    assert api.delete("/events/series").is_success
    with sessions() as db:
        assert db.scalar(select(Event)) is None


def test_google_echo_of_api_change_does_not_duplicate_or_write_back(api, google, sessions):
    created = api.post("/events", json=ALL_DAY).json()
    google.page(google_resource(created))
    assert api.post("/sync").is_success
    # PostgreSQL changes xmin when a new transaction rewrites a row.
    version = select(literal_column("xmin")).select_from(Event)
    with sessions() as db:
        before = db.execute(version).scalar_one()
    google.page(google_resource(created), token="second")
    assert api.post("/sync").is_success
    with sessions() as db:
        assert db.execute(version).scalar_one() == before
    assert api.get("/events").json() == [created]
    assert [request.method for request in google.requests] == ["POST", "GET", "GET"]


@pytest.mark.parametrize("page_token", ["more", 7])
def test_ambiguous_last_page_cannot_prune_a_calendar(api, google, page_token):
    google.page(event("keep"), token="old")
    assert api.post("/sync").is_success
    original = api.get("/events").json()
    google.fail(410)
    google.page(event("partial"), next_page="second")
    ambiguous = {"items": [], "nextPageToken": page_token, "nextSyncToken": "premature"}
    google.replies.append(httpx.Response(200, json=ambiguous))

    assert api.post("/sync").status_code == 502
    assert api.get("/events").json() == original
    assert api.get("/sync").json()["failures"] == 1
    google.page(token="new")
    assert api.post("/sync").is_success
    assert google.requests[-1].url.params["syncToken"] == "old"


def test_full_resync_keeps_an_unchanged_event(api, google):
    unchanged = event("same")
    google.page(unchanged, event("removed"))
    assert api.post("/sync").is_success
    original = api.get("/events/same").json()

    google.fail(410)
    google.page(unchanged, token="new")
    assert api.post("/sync").is_success
    assert api.get("/events").json() == [original]


def test_pull_repairs_failed_commit_after_google_write(api, google, monkeypatch):
    def fail_commit(self):
        raise RuntimeError("Connection lost before commit")

    with monkeypatch.context() as patch:
        patch.setattr(Session, "commit", fail_commit)
        with pytest.raises(RuntimeError, match="Connection lost"):
            api.post("/events", json=ALL_DAY)
    assert google_resource(api.get("/events").json()) == []
    sent = json.loads(google.requests[-1].content)
    created = {**sent, "status": "confirmed", "etag": '"1"'}
    google.page(created)
    assert api.portal.call(process_due, api.app.state.sessions, api.app.state.google)
    assert google_resource(api.get("/events").json()) == [created]


def test_full_resync_keeps_ids_even_after_partial_incremental_delete(api, google):
    retained = event("keep")
    google.page(retained, retained, event("stale"))
    assert api.post("/sync").is_success
    first = api.get("/events/keep").json()
    assert google_resource(first) == retained
    google.page({"id": "keep", "status": "cancelled"}, next_page="p2")
    google.fail(410)
    google.page(event("keep", summary="Rebuilt"), next_page="p3")
    google.page(event("new"), token="reset")
    assert api.post("/sync").is_success
    assert api.get("/events/" + first["local_id"]).json() == {**first, "summary": "Rebuilt"}
    assert api.get("/events/stale").status_code == 404
    assert [item["id"] for item in api.get("/events").json()] == ["keep", "new"]


def test_repeated_sync_page_fails_safely(api, google):
    google.page(event("original"))
    assert api.post("/sync").is_success
    for page in ["two", "three", "two"]:
        google.page(event("unfinished"), next_page=page)
    assert api.post("/sync").status_code == 502
    assert google_resource(api.get("/events").json()) == [event("original")]
    assert api.get("/sync").json()["failures"] == 1


def test_refresh_then_rate_limit_does_not_expire_session(api, google):
    google.fail(401)
    google.fail(429)
    assert api.post("/sync").status_code == 429
    assert api.get("/sync").json()["failures"] == 1
    google.page(event("retry"))
    assert api.post("/sync").is_success
    assert api.get("/sync").json()["failures"] == 0
