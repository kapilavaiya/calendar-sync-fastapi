"""Google OAuth and Calendar v3 HTTP adapter."""

from datetime import UTC, datetime, timedelta
from urllib.parse import quote

import httpx
from cryptography.fernet import Fernet
from pydantic import BaseModel, Field, ValidationError

from app.config import Settings
from app.models import Account

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"
EVENTS_URL = "https://www.googleapis.com/calendar/v3/calendars/primary/events"
CALENDAR_SCOPE = "https://www.googleapis.com/auth/calendar.events.owned"
RATE_LIMIT_REASONS = ("rateLimitExceeded", "userRateLimitExceeded", "quotaExceeded")
ERROR_MESSAGES = {
    400: "Google rejected the request",
    403: "Google denied access",
    404: "Event or calendar not found on Google",
    409: "Google event ID already exists",
    410: "Google resource or sync token expired",
    412: "Event has changed on Google. Sync and retry with the latest version.",
    429: "Google Calendar rate limit exceeded",
}


class GoogleError(Exception):
    """Only expose controlled messages, never Google payloads or request URLs."""

    def __init__(self, status: int, message: str):
        self.status = status
        super().__init__(message)


class Grant(BaseModel):
    access_token: str = Field(min_length=1)
    expires_in: int = Field(gt=0)
    refresh_token: str | None = None
    scope: str | None = None


def is_rate_limit(error: object) -> bool:
    """Google may return a quota failure as 403 with a list of reasons."""
    if not isinstance(error, dict) or not isinstance(error.get("errors"), list):
        return False
    return any(
        isinstance(detail, dict) and detail.get("reason") in RATE_LIMIT_REASONS
        for detail in error["errors"]
    )


async def request_json(client: httpx.AsyncClient, method: str, url: str, **kwargs) -> dict:
    try:
        response = await client.request(method, url, **kwargs)
    except httpx.HTTPError as exc:
        raise GoogleError(503, "Could not reach Google") from exc

    try:
        data = response.json() if response.content else {}
    except ValueError:
        data = None
    if response.is_success:
        if isinstance(data, dict):
            return data
        raise GoogleError(502, "Invalid response from Google")

    error = data.get("error") if isinstance(data, dict) else None
    if response.status_code == 401 or error == "invalid_grant":
        raise GoogleError(401, "Reconnect with Google at /auth/google")
    status = response.status_code
    if status == 403 and is_rate_limit(error):
        status = 429
    if status in ERROR_MESSAGES:
        raise GoogleError(status, ERROR_MESSAGES[status])
    raise GoogleError(502, "Google service error")


class Google:
    def __init__(self, settings: Settings, http: httpx.AsyncClient):
        self.settings = settings
        self.http = http
        self.cipher = Fernet(settings.token_encryption_key.get_secret_value().encode())

    async def _token(self, **params: str) -> Grant:
        data = await request_json(
            self.http,
            "POST",
            TOKEN_URL,
            data={
                "client_id": self.settings.google_client_id,
                "client_secret": self.settings.google_client_secret.get_secret_value(),
                **params,
            },
        )
        try:
            return Grant.model_validate(data)
        except ValidationError as exc:
            raise GoogleError(502, "Incomplete token response from Google") from exc

    async def exchange(self, code: str, verifier: str) -> tuple[str, Grant]:
        grant = await self._token(
            grant_type="authorization_code",
            redirect_uri=self.settings.google_redirect_uri,
            code=code,
            code_verifier=verifier,
        )
        if grant.scope is not None and CALENDAR_SCOPE not in grant.scope.split():
            raise GoogleError(403, "Grant Google Calendar access to continue")
        info = await request_json(
            self.http,
            "GET",
            USERINFO_URL,
            headers={"Authorization": f"Bearer {grant.access_token}"},
        )
        subject = info.get("sub")
        if not isinstance(subject, str) or not subject:
            raise GoogleError(502, "Missing Google account identifier")
        return subject, grant

    def save_grant(self, account: Account, grant: Grant) -> None:
        if grant.refresh_token:
            account.encrypted_refresh_token = self.cipher.encrypt(grant.refresh_token.encode())
        elif not account.encrypted_refresh_token:
            raise GoogleError(400, "Reconnect with Google to grant offline access")
        account.encrypted_access_token = self.cipher.encrypt(grant.access_token.encode())
        account.access_expires_at = datetime.now(UTC) + timedelta(seconds=grant.expires_in)

    async def _refresh(self, account: Account) -> None:
        token = self.cipher.decrypt(account.encrypted_refresh_token).decode()
        self.save_grant(account, await self._token(grant_type="refresh_token", refresh_token=token))

    async def events(
        self,
        account: Account,
        method: str,
        *,
        event_id: str | None = None,
        instances: bool = False,
        params: dict | None = None,
        body: dict | None = None,
        etag: str | None = None,
    ) -> dict:
        """Call while holding the account row lock so token refreshes cannot race."""
        url = EVENTS_URL if event_id is None else f"{EVENTS_URL}/{quote(event_id, safe='')}"
        if instances:
            url += "/instances"
        headers = {"If-Match": etag} if etag else {}

        async def send() -> dict:
            token = self.cipher.decrypt(account.encrypted_access_token).decode()
            headers["Authorization"] = f"Bearer {token}"
            return await request_json(
                self.http, method, url, params=params, json=body, headers=headers
            )

        if account.access_expires_at <= datetime.now(UTC) + timedelta(seconds=60):
            await self._refresh(account)
        try:
            return await send()
        except GoogleError as exc:
            if exc.status != 401:
                raise
            await self._refresh(account)
            return await send()
