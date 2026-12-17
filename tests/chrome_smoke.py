"""Opt-in end-to-end check using locally installed Google Chrome and an isolated schema."""

import json
from contextlib import contextmanager
from socket import socket
from threading import Thread
from time import monotonic, sleep
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import uvicorn
from playwright.sync_api import sync_playwright

from app.main import create_app
from tests.google_stub import TIMED, event, google_resource


@contextmanager
def serve(settings, google):
    with socket() as listener:
        listener.bind(("127.0.0.1", 0))
        base = f"http://127.0.0.1:{listener.getsockname()[1]}"
        settings.google_redirect_uri = base + "/auth/google/callback"
        app = create_app(settings, transport=httpx.MockTransport(google))
        server = uvicorn.Server(uvicorn.Config(app, access_log=False, log_level="warning"))
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = monotonic() + 10
            while not server.started:
                assert thread.is_alive() and monotonic() < deadline, "Uvicorn did not start"
                sleep(0.05)
            yield base
        finally:
            server.should_exit = True
            thread.join(timeout=10)


def test_chrome(settings, google):
    with serve(settings, google) as base, sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chrome", headless=True)
        page = browser.new_page(base_url=base)
        print(f"Google Chrome {browser.version}")
        # Share Chrome's cookie jar, intercepting the handoff to the Google consent screen.
        redirect = page.request.get("/auth/google", max_redirects=0)
        assert redirect.status == 302
        url = urlsplit(redirect.headers["location"])
        assert url.hostname == "accounts.google.com"
        query = parse_qs(url.query)
        google.challenge = query["code_challenge"][0]
        callback = urlencode({"state": query["state"][0], "code": "simulated-code"})
        response = page.goto("/auth/google/callback?" + callback)
        assert response.status == 200
        token = response.json()["access_token"]

        assert page.goto("/docs", timeout=60000).status == 200
        page.set_default_timeout(7000)
        page.locator(".auth-wrapper .authorize").click()
        modal = page.locator(".dialog-ux")
        modal.locator("input").fill(token)
        modal.locator("button").filter(has_text="Authorize").click()
        modal.locator("button").filter(has_text="Close").click()
        print("Signed in through callback and authorized Swagger UI")

        deadline = monotonic() + 8
        headers = {"Authorization": f"Bearer {token}"}
        while not page.request.get("/sync", headers=headers).json()["last_synced_at"]:
            assert monotonic() < deadline, "Initial import timed out"
            sleep(0.1)

        def execute(operation, path, status, *, event_id=None, body=None):
            block = page.locator(f'[id$="-{operation}"]')
            summary = block.locator(".opblock-summary-control")
            summary.click()
            block.get_by_role("button", name="Try it out").click()
            if event_id:
                block.locator('tr[data-param-name="event_id"] input').fill(event_id)
            if body:
                block.locator("textarea.body-param__text").fill(json.dumps(body))
            with page.expect_response(base + path) as reply:
                block.get_by_role("button", name="Execute", exact=True).click()
            assert reply.value.status == status, f"{operation} returned {reply.value.status}"
            print(reply.value.request.method, path, status)
            summary.click()
            return reply.value.json() if status != 204 else None

        body = {**TIMED, "recurrence": {"frequency": "weekly", "interval": 2, "count": 6}}
        created = execute("create_event_events_post", "/events", 201, body=body)
        assert created["recurrence"] == ["RRULE:FREQ=WEEKLY;INTERVAL=2;COUNT=6"]
        uid = created["id"]
        path = "/events/" + uid
        assert execute("get_event_events__event_id__get", path, 200, event_id=uid) == created

        # Supply the stubbed PATCH response only for the PATCH request. Polling runs concurrently.
        updated = event(
            uid,
            summary="Reviewed",
            etag='"2"',
            recurrence=["RRULE:FREQ=MONTHLY;INTERVAL=1;COUNT=4"],
        )
        google.patch_response = updated
        assert execute(
            "update_event_events__event_id__patch",
            path,
            200,
            event_id=uid,
            body={"summary": "Reviewed", "recurrence": {"frequency": "monthly", "count": 4}},
        ) == {**updated, "local_id": created["local_id"]}
        sent = next(req for req in google.requests if req.method == "PATCH")
        assert json.loads(sent.content)["recurrence"] == updated["recurrence"]
        execute("delete_event_events__event_id__delete", path, 204, event_id=uid)

        def read_events():
            return page.evaluate(
                """async token => {
                    const r = await fetch('/events', {headers: {Authorization: 'Bearer ' + token}});
                    if (!r.ok) throw new Error('HTTP ' + r.status);
                    return await r.json();
                }""",
                token,
            )

        assert read_events() == []
        for change in (
            event("external", recurrence=["RRULE:FREQ=DAILY;COUNT=5"]),
            event(
                "external", summary="Edited on Google", etag='"2"', recurrence=["RRULE:FREQ=WEEKLY"]
            ),
            {"id": "external", "status": "cancelled"},
        ):
            google.page(change)
            expected = [] if change["status"] == "cancelled" else [change]
            deadline = monotonic() + 8
            while google_resource(read_events()) != expected:
                assert monotonic() < deadline, "Automatic sync timed out"
                sleep(0.1)
            print("Observed automatic import", change.get("summary", "deleted"))
        browser.close()
