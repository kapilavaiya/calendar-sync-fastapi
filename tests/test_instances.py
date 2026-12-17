import json

import httpx
import pytest

from tests.google_stub import ALL_DAY, TIMED, event, google_resource


@pytest.fixture
def series(api):
    return api.post(
        "/events",
        json={**TIMED, "recurrence": {"frequency": "weekly", "count": 4}, "visibility": "private"},
    ).json()


def occurrence(parent, **changes):
    return event(
        "instance_one",
        recurringEventId=parent["id"],
        originalStartTime=parent["start"],
        **changes,
    )


def test_instance_listing_is_live_paginated_and_does_not_expand_mirror(api, google, series):
    item = occurrence(series)
    google.replies.append(
        httpx.Response(
            200,
            json={
                "items": [item, {"id": "hidden", "status": "cancelled"}],
                "nextPageToken": "next",
            },
        )
    )
    path = f"/events/{series['local_id']}/instances"
    result = api.get(
        path,
        params={
            "time_min": "2027-04-01T00:00:00Z",
            "time_max": "2027-06-01T00:00:00Z",
            "limit": 1,
            "page_token": "before",
        },
    )
    assert result.json() == {"items": [item], "next_page_token": "next"}
    request = google.requests[-1]
    assert request.url.path.endswith(f"/events/{series['id']}/instances")
    assert request.url.params["maxResults"] == "1"
    assert request.url.params["pageToken"] == "before"
    assert request.url.params["timeMin"] == "2027-04-01T00:00:00+00:00"
    assert request.url.params["showDeleted"] == "false"
    assert api.get("/events").json() == [series]
    assert api.get(path, params={"time_min": "2027-01-01"}).status_code == 422


def test_update_and_cancel_generated_occurrence(api, google, series):
    item = occurrence(series)
    path = f"/events/{series['id']}/instances/{item['id']}"
    edited = occurrence(series, summary="Moved", etag='"2"')
    google.replies.extend([httpx.Response(200, json=r) for r in (item, edited)])
    modified = api.patch(path, json={"summary": "Moved"}, headers={"If-Match": item["etag"]})
    assert google_resource(modified.json()) == edited
    assert google.requests[-1].url.path.endswith("/events/instance_one")
    assert google.requests[-1].headers["If-Match"] == item["etag"]
    assert json.loads(google.requests[-1].content) == {"summary": "Moved"}
    assert api.get("/events?kind=exception").json() == [modified.json()]
    google.replies.extend(
        [
            httpx.Response(200, json=r)
            for r in (
                edited,
                {**item, "status": "cancelled"},
            )
        ]
    )
    assert api.delete(path).status_code == 204
    request = google.requests[-1]
    assert request.method == "PATCH"
    assert request.headers["If-Match"] == edited["etag"]
    assert json.loads(request.content) == {"status": "cancelled"}
    assert api.get("/events").json() == [series]


def test_occurrence_cannot_modify_unrelated_event_or_stale_version(api, google, series):
    item = occurrence(series)
    path = f"/events/{series['id']}/instances/{item['id']}"
    google.replies.append(httpx.Response(200, json={**item, "recurringEventId": "other"}))
    assert api.delete(path).status_code == 404
    google.replies.append(httpx.Response(200, json=item))
    assert api.delete(path, headers={"If-Match": '"stale"'}).status_code == 412
    google.replies.append(httpx.Response(200, json=item))
    assert api.patch(path, json={"recurrence": {"frequency": "monthly"}}).status_code == 422
    assert [req.method for req in google.requests] == ["POST", "GET", "GET", "GET"]


@pytest.mark.parametrize("reply", ["still_active", "wrong_id", "empty"])
def test_cancel_requires_confirmation_for_this_occurrence(api, google, series, reply):
    item = occurrence(series)
    google.page(google_resource(series), item)
    assert api.post("/sync").is_success
    before = api.get("/events").json()
    assert len(before) == 2
    response = {
        "still_active": item,
        "wrong_id": {"id": "other", "status": "cancelled"},
        "empty": {},
    }[reply]
    google.replies.extend([httpx.Response(200, json=data) for data in (item, response)])

    path = f"/events/{series['id']}/instances/{item['id']}"
    assert api.delete(path).status_code == 502
    assert api.get("/events").json() == before


def test_filter_before_paging(api, google):
    google.page(
        event("a", summary="Budget", location="100% Studio"),
        event("b", summary="Remote", description="budget review"),
        event("c", **ALL_DAY, recurrence=["RRULE:FREQ=DAILY"]),
        event("d", summary="Budget", recurringEventId="c", originalStartTime=ALL_DAY["start"]),
        event("e", summary="Aside", recurrence=None),
    )
    assert api.post("/sync").is_success

    def ids(**filters):
        res = api.get("/events", params=filters)
        assert res.status_code == 200
        return [r["id"] for r in res.json()]

    assert ids(q="BuDGet", limit=1, offset=1) == ["b"]
    assert ids(q="%") == ["a"]
    assert ids(kind="single") == ["a", "b", "e"]
    assert ids(kind="series", start_date="2027-05-01", end_date="2027-05-01") == ["c"]
    assert ids(kind="exception", end_date="2027-04-21") == ["d"]
    assert ids(q="budget", kind="single", start_date="2027-05-01") == []
    assert api.get("/events?start_date=2027-06-01&end_date=2027-01-01").status_code == 422
