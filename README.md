# Calendar Sync

A FastAPI backend that mirrors each connected user's primary Google Calendar in PostgreSQL. It uses SQLAlchemy 2, Alembic, Pydantic, OAuth 2.0 and the Calendar v3 REST API.

- A successful create, patch or delete returns after Google accepts the change and PostgreSQL commits it. Reads come from PostgreSQL.
- A worker starts with FastAPI, imports the calendar after login, then polls for changes every 30 seconds by default. Keep the application running for automatic sync. No public webhook, Redis or separate scheduler is needed.
- Each account has its own events, OAuth credentials and sync cursor. Each response includes Google's `id` and a stable UUID called `local_id`. Event URLs accept either identifier.

## Configure Google

1. Create or select a [Google Cloud project](https://console.cloud.google.com/), then enable the [Google Calendar API](https://console.cloud.google.com/apis/library/calendar-json.googleapis.com).
2. Configure the [Google Auth Platform](https://console.cloud.google.com/auth/overview) consent screen. For an external app in testing, add the accounts you will use as test users. The requested scopes are `openid` for the stable account identifier and `https://www.googleapis.com/auth/calendar.events.owned` for calendar events.
3. Create an OAuth client of type **Web application**. Register exactly `http://localhost:8000/auth/google/callback` as an authorized redirect URI for local development.
4. For a new installation, create a private configuration file and generate a database password and a [Fernet](https://cryptography.io/en/latest/fernet/) key. Keep your existing `.env` when upgrading.

```sh
python3 - <<'PY'
import base64, os, secrets
from pathlib import Path

config = Path(".env.example").read_text()
config = config.replace("POSTGRES_PASSWORD=", "POSTGRES_PASSWORD=" + secrets.token_hex(24))
key = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode()
config = config.replace("TOKEN_ENCRYPTION_KEY=", "TOKEN_ENCRYPTION_KEY=" + key)
with os.fdopen(os.open(".env", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as file:
    file.write(config)
PY
```

Set `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` in `.env`. Keep `TOKEN_ENCRYPTION_KEY` stable across restarts so the worker can decrypt stored Google credentials. For an existing Compose database, set `POSTGRES_PASSWORD` to the current password for its `calendar` role. Compose uses the password in a connection URL, so use URL-safe characters. The local Python setup reads `DATABASE_URL` directly.

## Run with Docker Compose

```sh
docker compose up --build
```

Compose starts PostgreSQL 16 on localhost port 5433 and waits for it to be healthy. FastAPI applies pending Alembic revisions during startup, then serves requests on port 8000 and starts the sync task. The database uses a named volume. Keep the volume and your private settings across restarts.

## Run with local Python

Use Python 3.11+ and PostgreSQL 14 or newer. Start just the provided database with `docker compose up -d --wait db` or set `DATABASE_URL` in `.env` to point at an existing database. Grant the application role permission to create and alter its tables. FastAPI applies the same migrations on local startup.

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-dev.txt
uvicorn app.main:app --port 8000 --no-access-log
```

Check [health](http://localhost:8000/health) and the [interactive API docs](http://localhost:8000/docs). Access logs are disabled in the examples to keep OAuth callback codes out of logs. In deployment use HTTPS, register the matching `GOOGLE_REDIRECT_URI` and redact callback query strings and authorization headers in the reverse proxy.

## Database and migration workflow

The SQLAlchemy models in `app/models.py` supply the metadata for Alembic. Startup runs the committed revision chain under a PostgreSQL advisory lock so concurrent workers can safely start together. Startup fails if a migration fails. There is no separate table creation step.

| Table | Keys and indexes |
| --- | --- |
| `accounts` | UUID primary key, unique Google subject and API token hash, index on `next_sync_at` for polling |
| `events` | Composite primary key on `(account_id, google_id)`, unique `local_id`, account foreign key with cascading deletion, index for looking up exceptions by account and parent series ID |

Revision `0002` adds the local UUID to existing rows in place. The Google response stays in JSONB. Repeated syncs update the row with the same account and Google ID. Full imports mark the rows they see with `full_sync_id` and remove stale rows only after the final page arrives. The Google ID and local UUID remain stable for events that still exist.

When changing the ORM, use a development database with the current migrations applied. Run these commands from the project root in the activated virtual environment.

```sh
alembic upgrade head
# Edit app/models.py, then generate a revision
alembic revision --autogenerate -m "describe the model change"
# Review upgrade and downgrade, including any required backfill
alembic upgrade head
alembic check
alembic current
git add app/models.py migrations/versions/
```

Commit each reviewed revision with its model changes. The migration tests exercise a populated upgrade and generate a disposable revision from modified ORM metadata. A downgrade from `0002` removes the local ID mapping, so use it only on a disposable database or with a recovery plan.

## Sign in and try the API

Open [Google sign-in](http://localhost:8000/auth/google) in a browser. Use the same hostname as the redirect URI so the OAuth state cookie reaches the callback. Approve calendar access. The callback returns a local `access_token` in JSON. Copy its value into **Authorize** in Swagger UI or set the shell variable `TOKEN` for the examples below.

The application token expires after 24 hours. Signing in again rotates it. Background sync continues using an encrypted Google refresh token, independently of the application token. Signing in schedules an immediate pull. Check `GET /sync` for a non-null `last_synced_at` to confirm the first import completed.

| Method | Path | Behavior |
| --- | --- | --- |
| GET | `/health` | Check database access and the migrated schema |
| GET | `/auth/google` | Start browser authorization with state and PKCE |
| GET | `/auth/google/callback` | Exchange the authorization code and issue an API token |
| GET | `/events` | List all active events by ID. Add `?limit=100&offset=0` for pagination, up to 500 per page |
| GET | `/events/{id}` | Read one event |
| POST | `/events` | Create an event and return it with HTTP 201 |
| PATCH | `/events/{id}` | Update supplied fields and return Google's result |
| DELETE | `/events/{id}` | Delete an event and return HTTP 204 |
| GET | `/sync` | Check last success, next attempt, consecutive failures and last error |
| POST | `/sync` | Pull immediately, useful for troubleshooting |
| DELETE | `/auth/connection` | Stop syncing and erase the caller's local account, credentials and events. Google events remain intact. |

All event, sync and disconnect requests require `Authorization: Bearer <token>`. Disconnecting removes local credentials. The user can also revoke the OAuth grant in [Google Account connections](https://myaccount.google.com/connections).

### Create, read, update and delete

The following commands create and remove a real event on the signed-in user's primary calendar. Use a test account. Supply the token in your shell before running them.

```sh
BASE=http://localhost:8000
AUTH="Authorization: Bearer $TOKEN"
KEY=$(python3 -c "import uuid; print(uuid.uuid4())")

curl -fsS -H "$AUTH" "$BASE/sync"
curl -fsS -X POST "$BASE/events" -H "$AUTH" -H "Idempotency-Key: $KEY" \
  -H 'Content-Type: application/json' -d '{
    "summary": "Design review",
    "location": "Studio",
    "start": {"dateTime": "2027-04-21T10:00:00+05:30", "timeZone": "Asia/Kolkata"},
    "end": {"dateTime": "2027-04-21T11:00:00+05:30", "timeZone": "Asia/Kolkata"}
  }'

ID=$(printf '%s' "$KEY" | tr -d '-')
curl -fsS -H "$AUTH" "$BASE/events/$ID"
curl -fsS -X PATCH "$BASE/events/$ID" -H "$AUTH" \
  -H 'Content-Type: application/json' -d '{"summary":"Rescheduled review","location":null}'
curl -fsS -X DELETE "$BASE/events/$ID" -H "$AUTH"
```

To verify the reverse direction, create an event in the [Google Calendar web app](https://calendar.google.com/), wait for the next successful poll, then find it with `GET /events`. Edit its title in Google and check `GET /events/{id}` after the next poll. Delete it in Google and the same request will return 404 once synced.

- Set both boundaries to `{"date":"YYYY-MM-DD"}` for all-day events. The end is exclusive. For a one-day event on May 1, use May 2 for the end date. Timed events require an explicit UTC offset or `Z`. An optional `timeZone` must be an IANA zone name.
- A patch can change either time boundary, subject to the combined period being valid. Send both together to switch between timed and all-day events. Send `null` to clear the location or description.
- Use `summary` or `title` for the event title. Responses use Google's `summary` field. PostgreSQL stores the complete Google resource as JSONB, including any fields this API doesn't edit, such as attendees.

### Create and manage a recurring series

In [Swagger UI](http://localhost:8000/docs#/Events/create_event_events_post), authorize with your local API token. Open **POST /events**, select **Try it out** and use this request to schedule six meetings two weeks apart.

```json
{
  "summary": "Team planning",
  "description": "Review priorities",
  "start": {"dateTime": "2027-04-21T10:00:00+05:30", "timeZone": "Asia/Kolkata"},
  "end": {"dateTime": "2027-04-21T11:00:00+05:30", "timeZone": "Asia/Kolkata"},
  "location": "Studio",
  "recurrence": {"frequency": "weekly", "interval": 2, "count": 6}
}
```

The API sends one [recurring event](https://developers.google.com/workspace/calendar/api/guides/recurringevents) to Google. The returned `id` identifies the series, and `recurrence` contains the native Google rule array, here `["RRULE:FREQ=WEEKLY;INTERVAL=2;COUNT=6"]`.

| Schedule | Request value for `recurrence` |
| --- | --- |
| Every day, indefinitely | `{"frequency":"daily"}` |
| Every three days through May 31 | `{"frequency":"daily","interval":3,"until":"2027-05-31"}` |
| Every other week for six meetings | `{"frequency":"weekly","interval":2,"count":6}` |
| Every third month for four meetings | `{"frequency":"monthly","interval":3,"count":4}` |

The first start sets the weekday or day of the month. Months without that day are skipped. `interval` defaults to 1. Both `interval` and `count` must be positive integers. Specify at most one end condition. The first event counts toward `count`. The `until` date includes that entire day in the event's time zone. For timed series, provide one shared IANA zone on the start or end, or both. All-day series use date-only boundaries. [Google's recurrence and time zone guide](https://developers.google.com/workspace/calendar/api/concepts/events-calendars) and [RFC 5545](https://www.rfc-editor.org/rfc/rfc5545#section-3.3.10) describe these rules.

- **Edit the series** with `PATCH /events/{id}` and the parent ID. For example, send `{"summary":"Monthly review","recurrence":{"frequency":"monthly","count":4}}`. Supplying a rule replaces the full recurrence array, including any previously imported exclusions. Omit `recurrence` to preserve the existing rules. Send `{"recurrence":null}` to turn the parent into a one-time event.
- **Delete the series** with `DELETE /events/{id}` and the parent ID. Google removes the series and the database removes its local records, including exceptions.
- **Find the parent** from an edited occurrence using its `recurringEventId`. A request targeting the occurrence's own ID changes just that occurrence. To change the rule, use the parent ID.

The worker requests `singleEvents=false` and `showDeleted=true`. It imports parent rules and changed occurrences without expanding all dates. Cancelled occurrences are stored as hidden exceptions while the series exists. To test inbound sync, edit a series in Google Calendar, select **All events**, and check `GET /events/{id}` after the next poll. No manual sync call is needed.

## Consistency and recovery

The API and polling task use SQLAlchemy async sessions with psycopg and an async HTTPX client. Requests get independent sessions that roll back on failure and close when the request finishes. Logs cover worker startup, changed calendars, event writes and errors without including event bodies, authorization codes or token values.

PostgreSQL row locks serialize writes and pulls for a given account. Background workers use `FOR UPDATE SKIP LOCKED` so multiple processes can handle different accounts. Each pull follows Google's [incremental sync protocol](https://developers.google.com/workspace/calendar/api/guides/sync). Every page and the final cursor commit together. A 410 response rolls back the partial pull, then reconciles a full snapshot for that account in the same transaction. A failure keeps the previous snapshot and cursor. Transient failures back off exponentially, up to 15 minutes with default settings. A rejected refresh grant pauses automatic sync until sign-in.

The default polling interval is configurable through `SYNC_INTERVAL_SECONDS`. It measures the delay after a successful pull. Actual latency also depends on calendar size, service availability and the number of connected accounts.

- PATCH and DELETE send the stored [Google ETag](https://developers.google.com/workspace/calendar/api/guides/version-resources) as `If-Match`. Clients can also send the exact `etag` from GET, including quotes. On 412, pull again, inspect the current event and reapply the intended change.
- Google and PostgreSQL cannot commit in a single transaction. If Google succeeds and the database commit or network response fails, the next pull reconciles the change. A rejected Google write never creates a local-only event. Failed writes are returned to the caller for retry.
- For POST retries, reuse the optional UUID `Idempotency-Key`. The API uses its lowercase hex form as the [Google event ID](https://developers.google.com/workspace/calendar/api/v3/reference/events). If Google returns 409 for an existing ID, sync and fetch that ID to check the original result. Omitting the header generates a fresh ID each time.

## Test

The suite uses a real PostgreSQL database and simulates Google at the HTTP boundary. Each integration test runs Alembic in a unique temporary schema and removes the schema afterwards. No Google credentials or Google network requests are needed. Use a database role with permission to create schemas.

```sh
source .venv/bin/activate
python -m pip install -r requirements-dev.txt
# Use the configured local development database, or set a dedicated test URL instead.
export TEST_DATABASE_URL="$(python -c 'from app.config import DatabaseSettings; print(DatabaseSettings().database_url)')"
python -m pytest -q
ruff check .
ruff format --check .
```

Without `TEST_DATABASE_URL`, pytest runs only model validation tests and skips PostgreSQL integration tests. To verify schema parity against an already migrated database, run `alembic check` with `DATABASE_URL` configured.

### Optional Chrome smoke test

For local setup, if the database and encryption key are configured but either Google credential is missing, `/docs` remains available and `/health` reports `degraded`. The API disables Google sign-in and polling until both credentials are present. After editing `.env`, run `docker compose up -d api` or restart your local Uvicorn process.

To exercise Swagger UI in an installed Google Chrome browser, set `TEST_DATABASE_URL` as above and run the following commands in the project virtual environment.

```sh
python -m pip install playwright
python -m pytest -q -s tests/chrome_smoke.py
```

This optional test launches headless Chrome, starts a temporary Uvicorn server, and uses a dedicated PostgreSQL schema. It simulates the Google consent response and Calendar requests. It uses the real Swagger UI to authorize, create, read, update and delete a series, then checks for automatically imported series changes in the browser. Chrome needs network access to load Swagger UI assets from the CDN.
