import base64
import json
from hashlib import sha256
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import httpx

from app.google import CALENDAR_SCOPE, EVENTS_URL, TOKEN_URL, USERINFO_URL

TIMED = {
    "summary": "Design review",
    "start": {"dateTime": "2027-04-21T10:00:00+05:30", "timeZone": "Asia/Kolkata"},
    "end": {"dateTime": "2027-04-21T11:00:00+05:30", "timeZone": "Asia/Kolkata"},
}
ALL_DAY = {
    "summary": "Holiday",
    "start": {"date": "2027-05-01"},
    "end": {"date": "2027-05-02"},
}


def event(uid, **fields):
    return {**TIMED, "id": uid, "etag": '"1"', "status": "confirmed", **fields}


def google_resource(data):
    """Compare the Google fields exactly, checking each API row has a local UUID."""
    if isinstance(data, list):
        return [google_resource(item) for item in data]
    result = data.copy()
    assert UUID(result.pop("local_id")).version == 4
    return result


class GoogleStub:
    """Script Google responses at the HTTP boundary, keeping real OAuth and DB code."""

    def __init__(self):
        self.subject = "alice"
        self.challenge = None
        self.requests = []
        self.replies = []
        self.patch_response = None
        self.refreshes = 0
        self.revoked = False
        self.scope = f"openid {CALENDAR_SCOPE}"

    def login(self, client):
        redirect = client.get("/auth/google", follow_redirects=False)
        assert redirect.status_code == 302
        query = parse_qs(urlsplit(redirect.headers["location"]).query)
        assert query["access_type"] == ["offline"]
        assert query["code_challenge_method"] == ["S256"]
        self.challenge = query["code_challenge"][0]
        response = client.get(
            "/auth/google/callback", params={"state": query["state"][0], "code": "auth-code"}
        )
        assert response.status_code == 200, response.text
        assert response.headers["cache-control"] == "no-store"
        assert "refresh" not in response.text
        assert "oauth_flow" not in client.cookies
        token = response.json()["access_token"]
        client.headers["Authorization"] = f"Bearer {token}"
        return token

    def __call__(self, request):
        if str(request.url) == TOKEN_URL:
            form = parse_qs(request.content.decode())
            assert form["client_secret"] == ["test-secret"]
            if form["grant_type"] == ["refresh_token"]:
                self.refreshes += 1
                assert form["refresh_token"] == ["refresh"]
                if self.revoked:
                    return httpx.Response(400, json={"error": "invalid_grant"})
                return httpx.Response(200, json={"access_token": "renewed", "expires_in": 3600})
            verifier = form["code_verifier"][0].encode()
            assert base64.urlsafe_b64encode(sha256(verifier).digest()).decode().rstrip("=") == (
                self.challenge
            )
            return httpx.Response(
                200,
                json={
                    "access_token": "google-token",
                    "expires_in": 3600,
                    "refresh_token": "refresh",
                    "scope": self.scope,
                },
            )
        if str(request.url) == USERINFO_URL:
            assert request.headers["Authorization"] == "Bearer google-token"
            return httpx.Response(200, json={"sub": self.subject})
        assert str(request.url).startswith(EVENTS_URL)
        assert request.headers["Authorization"] in {"Bearer google-token", "Bearer renewed"}
        self.requests.append(request)
        if self.replies:
            return self.replies.pop(0)
        if request.method == "PATCH" and self.patch_response is not None:
            return httpx.Response(200, json=self.patch_response)
        if request.method == "POST":
            return httpx.Response(
                200, json={**json.loads(request.content), "etag": '"1"', "status": "confirmed"}
            )
        if request.method == "DELETE":
            return httpx.Response(204)
        if request.method == "GET":
            return httpx.Response(200, json={"items": [], "nextSyncToken": "empty"})
        raise AssertionError(f"Unexpected {request.method}")

    def page(self, *events, token="first", next_page=None):
        data = {"items": events}
        if next_page:
            data["nextPageToken"] = next_page
        else:
            data["nextSyncToken"] = token
        self.replies.append(httpx.Response(200, json=data))

    def fail(self, status):
        self.replies.append(httpx.Response(status, json={"error": {"message": "private"}}))
