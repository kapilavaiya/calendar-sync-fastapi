import base64
import secrets
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from urllib.parse import urlencode

from cryptography.fernet import InvalidToken
from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from sqlalchemy import select

from app.dependencies import DB, CurrentAccount, GoogleClient
from app.google import AUTH_URL, CALENDAR_SCOPE
from app.models import Account
from app.schemas import AccessToken

router = APIRouter(prefix="/auth", tags=["Authentication"])
STATE_COOKIE = "oauth_flow"
STATE_TTL = 600
TOKEN_TTL = 86400


@router.get("/google", response_class=RedirectResponse)
async def login(google: GoogleClient) -> RedirectResponse:
    """Open this URL in a browser to connect a Google account."""
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    params = urlencode(
        {
            "client_id": google.settings.google_client_id,
            "redirect_uri": google.settings.google_redirect_uri,
            "response_type": "code",
            "scope": f"openid {CALENDAR_SCOPE}",
            "access_type": "offline",
            "prompt": "consent",
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
    )
    response = RedirectResponse(f"{AUTH_URL}?{params}", status_code=302)
    response.set_cookie(
        STATE_COOKIE,
        google.cipher.encrypt(f"{state}.{verifier}".encode()).decode(),
        max_age=STATE_TTL,
        httponly=True,
        samesite="lax",
        secure=google.settings.google_redirect_uri.startswith("https://"),
        path="/auth/google/callback",
    )
    return response


@router.get("/google/callback")
async def callback(
    request: Request,
    response: Response,
    db: DB,
    google: GoogleClient,
    state: str = "",
    code: str = "",
    error: str | None = None,
) -> AccessToken:
    """Exchange the authorization code for a local API session and schedule the first pull."""
    try:
        cookie = request.cookies.get(STATE_COOKIE, "")
        flow = google.cipher.decrypt(cookie.encode(), ttl=STATE_TTL).decode()
        expected, verifier = flow.split(".", 1)
    except (InvalidToken, ValueError):
        raise HTTPException(400, "Missing or expired login. Start at /auth/google") from None
    if not secrets.compare_digest(expected.encode(), state.encode()):
        raise HTTPException(400, "Invalid OAuth state")
    if error or not code:
        raise HTTPException(400, "Google authorization was not completed")

    subject, grant = await google.exchange(code, verifier)
    account = await db.scalar(
        select(Account).where(Account.google_subject == subject).with_for_update()
    )
    if account is None:
        account = Account(google_subject=subject)
        db.add(account)
    google.save_grant(account, grant)
    now = datetime.now(UTC)
    token = secrets.token_urlsafe(32)
    account.api_token_hash = sha256(token.encode()).digest()
    account.api_token_expires_at = now + timedelta(seconds=TOKEN_TTL)
    account.next_sync_at = now
    account.failures = 0
    account.last_error = None
    await db.commit()

    response.delete_cookie(STATE_COOKIE, path="/auth/google/callback")
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return AccessToken(access_token=token, expires_in=TOKEN_TTL)


@router.delete("/connection", status_code=204)
async def disconnect(db: DB, account: CurrentAccount) -> None:
    """Stop syncing and delete this account's local data. Google events are unaffected."""
    await db.delete(account)
    await db.commit()
