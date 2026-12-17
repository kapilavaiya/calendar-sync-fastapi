import logging
from datetime import UTC, date, datetime
from typing import Annotated, Literal
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Header, HTTPException, Query
from pydantic import TypeAdapter
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.dependencies import DB, CurrentAccount, GoogleClient
from app.google import Google, GoogleError
from app.models import Account, Event
from app.schemas import EventCreate, EventPatch, EventRead, Timed, When, check_period
from app.sync import apply_events

logger = logging.getLogger("uvicorn.error.calendar.events")
router = APIRouter(prefix="/events", tags=["Events"])
when = TypeAdapter(When)
IfMatch = Annotated[str | None, Header(description="Expected Google ETag, including quotes")]


def event_body(data: EventCreate | EventPatch, current: dict | None = None) -> dict:
    """Translate the public recurrence input into a single Calendar event resource."""
    body = data.model_dump(mode="json", exclude_unset=True, exclude_none=current is None)
    current = current or {}
    if "recurrence" in body:
        if current.get("recurringEventId"):
            raise HTTPException(422, "Change recurrence using the parent recurringEventId")
        if data.recurrence is None:
            body["recurrence"] = []
    if not (data.start or data.end or data.recurrence):
        return body

    try:
        start = data.start or when.validate_python(current.get("start"))
        end = data.end or when.validate_python(current.get("end"))
        check_period(start, end)
        if not body.get("recurrence", current.get("recurrence")):
            return body
        zone = None
        if isinstance(start, Timed) and isinstance(end, Timed):
            name = start.timeZone or end.timeZone or (current.get("start") or {}).get("timeZone")
            if not name or (end.timeZone and end.timeZone != name):
                raise ValueError("Use one shared IANA timeZone for a timed series")
            zone = ZoneInfo(name)
            for key, boundary in (("start", start), ("end", end)):
                if key in body or boundary.timeZone is None:
                    body[key] = boundary.model_dump(mode="json")
                    body[key]["timeZone"] = zone.key
        if data.recurrence:
            body["recurrence"] = [data.recurrence.rrule(start, zone)]
        return body
    except (ValueError, OverflowError, ZoneInfoNotFoundError) as exc:
        raise HTTPException(422, str(exc)) from exc


async def local_event(db: AsyncSession, account: Account, event_id: str) -> EventRead:
    # A canonical hyphenated UUID is local. Google IDs include 32-digit hex strings.
    lookup = Event.google_id == event_id
    if len(event_id) == 36:
        try:
            local_id = UUID(event_id)
        except ValueError:
            pass
        else:
            if str(local_id) == event_id.lower():
                lookup = Event.local_id == local_id
    row = (
        await db.execute(
            select(Event.local_id, Event.resource).where(Event.account_id == account.id, lookup)
        )
    ).one_or_none()
    if row is None or row.resource.get("status") == "cancelled":
        raise HTTPException(404, "Event not found")
    return EventRead.model_validate({**row.resource, "local_id": row.local_id})


@router.get("", response_model_exclude_unset=True)
async def list_events(
    db: DB,
    account: CurrentAccount,
    limit: Annotated[int | None, Query(ge=1, le=500)] = None,
    offset: Annotated[int, Query(ge=0)] = 0,
    q: Annotated[str | None, Query(min_length=1, max_length=200)] = None,
    kind: Literal["single", "series", "exception"] | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
) -> list[EventRead]:
    """Filter active events, then paginate by ID.

    q searches title, description and location. Dates include both endpoints and match
    the returned start date (first start for a series). Use /instances for occurrences.
    """
    if start_date and end_date and end_date < start_date:
        raise HTTPException(422, "end_date must be on or after start_date")
    query = (
        select(Event.local_id, Event.resource)
        .where(Event.account_id == account.id, Event.resource["status"].astext != "cancelled")
        .order_by(Event.google_id)
        .limit(limit)
        .offset(offset)
    )
    if q:
        query = query.where(
            or_(
                *(
                    Event.resource[field].astext.icontains(q, autoescape=True)
                    for field in ("summary", "description", "location")
                )
            )
        )
    if kind:
        parent = Event.resource["recurringEventId"].astext
        has_rule = Event.resource["recurrence"][0].astext.is_not(None)
        if kind == "exception":
            query = query.where(parent.is_not(None))
        elif kind == "series":
            query = query.where(has_rule)
        else:
            query = query.where(parent.is_(None), has_rule.is_not(True))
    if start_date or end_date:
        start = Event.resource["start"]
        day = func.coalesce(start["date"].astext, func.left(start["dateTime"].astext, 10))
        if start_date:
            query = query.where(day >= start_date.isoformat())
        if end_date:
            query = query.where(day <= end_date.isoformat())
    rows = await db.execute(query)
    return [EventRead.model_validate({**resource, "local_id": uid}) for uid, resource in rows]


@router.get("/{event_id}", response_model_exclude_unset=True)
async def get_event(event_id: str, db: DB, account: CurrentAccount) -> EventRead:
    return await local_event(db, account, event_id)


def verify_write(result: dict, event_id: str, *, cancelling: bool = False) -> None:
    """Only mirror a POST or PATCH response for the requested event and operation."""
    if result.get("id") != event_id:
        raise GoogleError(502, "Google returned an unexpected event ID")
    allowed = ("cancelled",) if cancelling else ("confirmed", "tentative")
    if result.get("status") not in allowed:
        raise GoogleError(502, "Google returned an unexpected event status")


@router.post("", status_code=201, response_model_exclude_unset=True)
async def create_event(
    data: EventCreate,
    db: DB,
    account: CurrentAccount,
    google: GoogleClient,
    idempotency_key: Annotated[UUID | None, Header()] = None,
) -> EventRead:
    """Create one event or a native series. Use its returned id for whole-series edits.

    For a timed series, specify one shared IANA timeZone. Reuse the UUID header on retries.
    """
    body = event_body(data)
    body["id"] = (idempotency_key or uuid4()).hex
    created = await google.events(account, "POST", body=body)
    verify_write(created, body["id"])
    await apply_events(db, account, [created])
    saved = await local_event(db, account, created["id"])
    await db.commit()
    logger.info("Event created local_id=%s recurring=%s", saved.local_id, bool(saved.recurrence))
    return saved


async def modify(
    db: AsyncSession,
    account: Account,
    google: Google,
    event: dict,
    if_match: str | None,
    patch: dict | None,
) -> EventRead | None:
    if if_match is not None and if_match != event["etag"]:
        raise HTTPException(412, "Event has changed. Retrieve the latest version.")
    cancelled = {
        key: event[key] for key in ("id", "recurringEventId", "originalStartTime") if key in event
    }
    cancelled["status"] = "cancelled"
    # Google handles a single occurrence cancellation as an update to the instance.
    body = patch
    if patch is None and event.get("recurringEventId"):
        body = {"status": "cancelled"}
    method = "DELETE" if body is None else "PATCH"
    try:
        result = await google.events(
            account, method, event_id=event["id"], etag=event["etag"], body=body
        )
    except GoogleError as exc:
        if exc.status in (404, 410):
            await apply_events(db, account, [cancelled])
            await db.commit()
            if patch is None:
                return None
            raise HTTPException(404, "Event no longer exists on Google") from exc
        if exc.status == 412:
            account.next_sync_at = datetime.now(UTC)
            await db.commit()
        raise

    if method == "PATCH":
        verify_write(result, event["id"], cancelling=patch is None)
    if patch is None:
        await apply_events(db, account, [cancelled])
        saved = None
    else:
        await apply_events(db, account, [result])
        saved = await local_event(db, account, result["id"])
    await db.commit()
    return saved


@router.patch("/{event_id}", response_model_exclude_unset=True)
async def update_event(
    event_id: str,
    data: EventPatch,
    db: DB,
    account: CurrentAccount,
    google: GoogleClient,
    if_match: IfMatch = None,
) -> EventRead:
    """Use the series ID to edit all occurrences. Omitted fields stay unchanged."""
    event = await local_event(db, account, event_id)
    resource = event.model_dump(mode="json", exclude_unset=True, exclude={"local_id"})
    patch = event_body(data, resource)
    updated = await modify(db, account, google, resource, if_match, patch)
    logger.info("Event updated local_id=%s", event.local_id)
    assert updated is not None
    return updated


@router.delete("/{event_id}", status_code=204)
async def delete_event(
    event_id: str,
    db: DB,
    account: CurrentAccount,
    google: GoogleClient,
    if_match: IfMatch = None,
) -> None:
    """Delete one event, or the entire recurring series when given its parent ID."""
    event = await local_event(db, account, event_id)
    await modify(db, account, google, event.model_dump(exclude_unset=True), if_match, None)
    logger.info("Event deleted local_id=%s", event.local_id)
