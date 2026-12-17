import json

import httpx
import pytest
from sqlalchemy import select

from app.models import Event
from app.sync import process_due
from tests.google_stub import ALL_DAY, TIMED, event, google_resource


@pytest.mark.parametrize(
    ("timing", "recurrence", "expected"),
    [
        (TIMED, {"frequency": "daily"}, "FREQ=DAILY;INTERVAL=1"),
        (
            TIMED,
            {"frequency": "WEEKLY", "interval": 2, "count": 6},
            "FREQ=WEEKLY;INTERVAL=2;COUNT=6",
        ),
        (
            TIMED,
            {"frequency": "monthly", "until": "2027-08-21"},
            "FREQ=MONTHLY;INTERVAL=1;UNTIL=20270821T182959Z",
        ),
        (
            ALL_DAY,
            {"frequency": "daily", "interval": 3, "until": "2027-05-07"},
            "FREQ=DAILY;INTERVAL=3;UNTIL=20270507",
        ),
        (
            {
                "start": {"dateTime": "2027-02-26T09:00:00-05:00", "timeZone": "America/New_York"},
                "end": {"dateTime": "2027-02-26T10:00:00-05:00"},
            },
            {"frequency": "weekly", "until": "2027-03-26"},
            "FREQ=WEEKLY;INTERVAL=1;UNTIL=20270327T035959Z",
        ),
    ],
)
def test_create_one_native_series(api, google, timing, recurrence, expected):
    data = {
        "title": "Team meeting",
        "description": "Review tasks",
        "location": "Room 1",
        "start": timing["start"],
        "end": timing["end"],
        "recurrence": recurrence,
    }
    response = api.post("/events", json=data)
    assert response.status_code == 201, response.text
    created = response.json()
    assert [req.method for req in google.requests] == ["POST"]
    sent = json.loads(google.requests[0].content)
    assert sent["recurrence"] == created["recurrence"] == [f"RRULE:{expected}"]
    assert "title" not in sent and sent["summary"] == data["title"]
    assert sent["description"] == data["description"]
    assert sent["location"] == data["location"]
    if "timeZone" in timing["start"]:
        assert sent["end"]["timeZone"] == timing["start"]["timeZone"]
    assert api.get("/events").json() == [created]
    assert api.get("/events/" + created["id"]).json() == created


@pytest.mark.parametrize(
    "invalid",
    [
        {"frequency": "yearly"},
        {"frequency": "daily", "interval": 0},
        {"frequency": "daily", "interval": True},
        {"frequency": "monthly", "count": -1},
        {"frequency": "weekly", "count": 1.5},
        {"frequency": "weekly", "count": 3, "until": "2027-06-01"},
        {"frequency": "weekly", "until": "2027-04-20"},
        {"frequency": "weekly", "until": "invalid"},
    ],
)
def test_reject_invalid_series_before_writing(api, google, invalid):
    assert api.post("/events", json={**TIMED, "recurrence": invalid}).status_code == 422
    assert not google.requests
    assert api.get("/events").json() == []


def test_series_requires_a_common_zone(api, google):
    body = {**TIMED, "recurrence": {"frequency": "monthly"}}
    body["end"] = {**body["end"], "timeZone": "UTC"}
    assert api.post("/events", json=body).status_code == 422
    for key in ("start", "end"):
        body[key] = {"dateTime": body[key]["dateTime"]}
    assert api.post("/events", json=body).status_code == 422
    assert not google.requests


def test_patch_and_delete_entire_series(api, google):
    created = api.post("/events", json={**TIMED, "recurrence": {"frequency": "daily"}}).json()
    uid = created["id"]
    path = "/events/" + uid
    expected = event(
        uid, summary="Rescheduled", etag='"2"', recurrence=["RRULE:FREQ=DAILY;INTERVAL=1"]
    )
    google.replies.append(httpx.Response(200, json=expected))
    assert google_resource(api.patch(path, json={"summary": "Rescheduled"}).json()) == expected
    assert json.loads(google.requests[-1].content) == {"summary": "Rescheduled"}

    changed = {**expected, "recurrence": ["RRULE:FREQ=MONTHLY;INTERVAL=3;COUNT=4"], "etag": '"3"'}
    google.replies.append(httpx.Response(200, json=changed))
    patch = {"recurrence": {"frequency": "monthly", "interval": 3, "count": 4}}
    assert google_resource(api.patch(path, json=patch).json()) == changed
    assert json.loads(google.requests[-1].content) == {"recurrence": changed["recurrence"]}
    assert google.requests[-1].headers["If-Match"] == '"2"'
    assert google_resource(api.get(path).json()) == changed

    assert api.delete(path).status_code == 204
    assert google.requests[-1].headers["If-Match"] == '"3"'
    assert [req.method for req in google.requests] == ["POST", "PATCH", "PATCH", "DELETE"]
    assert all(req.url.path.endswith(path) for req in google.requests[1:])
    assert api.get(path).status_code == 404
    assert api.get("/events").json() == []


def test_edit_google_series_and_remove_recurrence(api, google):
    rule = ["RRULE:FREQ=WEEKLY;BYDAY=MO,WE", "EXDATE;VALUE=DATE:20270503"]
    series = event("parent", **ALL_DAY, recurrence=rule)
    exception = event("child", recurringEventId="parent", originalStartTime=series["start"])
    google.page(series, exception)
    assert api.portal.call(process_due, api.app.state.sessions, api.app.state.google)
    assert api.get("/events/parent").json()["recurrence"] == rule
    assert (
        api.patch("/events/child", json={"recurrence": {"frequency": "daily"}}).status_code == 422
    )
    assert len(google.requests) == 1

    one_time = event("parent", **ALL_DAY, etag='"2"')
    google.replies.append(httpx.Response(200, json=one_time))
    assert (
        google_resource(api.patch("/events/parent", json={"recurrence": None}).json()) == one_time
    )
    assert json.loads(google.requests[-1].content) == {"recurrence": []}
    assert google_resource(api.get("/events").json()) == [one_time]


def test_deleted_google_series_cannot_leave_exceptions_on_later_pages(api, google, sessions):
    series = event("series", recurrence=["RRULE:FREQ=WEEKLY;COUNT=4"])
    other = event("other", recurrence=["RRULE:FREQ=MONTHLY"])
    exception = event("child", recurringEventId="series", originalStartTime=series["start"])
    google.page(series, exception, other)
    assert api.post("/sync").is_success
    google.page({"id": "series", "status": "cancelled"}, next_page="second")
    google.page(exception, {**exception, "id": "deleted-child", "status": "cancelled"})
    assert api.post("/sync").is_success
    assert google_resource(api.get("/events").json()) == [other]
    with sessions() as db:
        assert list(db.scalars(select(Event.google_id))) == ["other"]


def test_patch_one_time_event_into_series_and_shift_start(api, google):
    original = api.post("/events", json=TIMED).json()
    path = "/events/" + original["id"]
    series = {**original, "recurrence": ["RRULE:FREQ=DAILY;INTERVAL=1;UNTIL=20270421T182959Z"]}
    google.replies.append(httpx.Response(200, json=google_resource(series)))
    patch = {"recurrence": {"frequency": "daily", "until": "2027-04-21"}}
    assert api.patch(path, json=patch).json() == series
    assert json.loads(google.requests[-1].content) == {"recurrence": series["recurrence"]}

    start = {"dateTime": "2027-04-21T10:30:00+05:30"}
    moved = {**series, "start": {**start, "timeZone": "Asia/Kolkata"}}
    google.replies.append(httpx.Response(200, json=google_resource(moved)))
    assert api.patch(path, json={"start": start}).json() == moved
    assert json.loads(google.requests[-1].content) == {"start": moved["start"]}
    assert api.get(path).json() == moved


def test_failed_remote_series_edit_and_delete_leave_local_data_intact(api, google):
    original = api.post("/events", json={**ALL_DAY, "recurrence": {"frequency": "weekly"}}).json()
    path = "/events/" + original["id"]
    google.fail(412)
    patch = {"recurrence": {"frequency": "monthly", "count": 3}}
    assert api.patch(path, json=patch).status_code == 412
    google.fail(500)
    assert api.delete(path).status_code == 502
    assert api.get(path).json() == original
