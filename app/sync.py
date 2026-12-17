"""Per-account synchronization. The caller holds the account row lock until commit."""

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from pydantic import ValidationError
from sqlalchemy import delete, func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.google import Google, GoogleError
from app.models import Account, Event
from app.schemas import GoogleEvent

logger = logging.getLogger("uvicorn.error.calendar.sync")


async def apply_events(
    db: AsyncSession,
    account: Account,
    items: list[dict],
    *,
    inactive_parents: set[str] | None = None,
    full_sync_id: UUID | None = None,
) -> None:
    latest = {}
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"]:
            raise GoogleError(502, "Invalid Google event")
        latest[item["id"]] = item

    removed = []
    rows = []
    standalone = []
    for event_id, item in latest.items():
        # Google can send exceptions on a later page than their cancelled parent.
        if inactive_parents and item.get("recurringEventId") in inactive_parents:
            continue
        if item.get("status") == "cancelled":
            # Keep exceptions to a recurring rule, even when the occurrence is cancelled.
            # Such an exception can lack an etag and most other event fields.
            if not (item.get("recurringEventId") and item.get("originalStartTime")):
                removed.append(event_id)
                continue
        else:
            try:
                GoogleEvent.model_validate(item)
            except ValidationError as exc:
                raise GoogleError(502, "Incomplete Google event") from exc
            if not item.get("recurrence") and not item.get("recurringEventId"):
                standalone.append(event_id)
        rows.append({"account_id": account.id, "google_id": event_id, "resource": item})

    if rows:
        if full_sync_id is not None:
            for row in rows:
                row["full_sync_id"] = full_sync_id
        stmt = insert(Event).values(rows)
        changes = {"resource": stmt.excluded.resource}
        # Ignore unchanged echoes. A full snapshot must still mark every surviving row.
        needs_update = None
        if full_sync_id is not None:
            changes["full_sync_id"] = stmt.excluded.full_sync_id
        else:
            needs_update = Event.resource.is_distinct_from(stmt.excluded.resource)
        await db.execute(
            stmt.on_conflict_do_update(
                index_elements=[Event.account_id, Event.google_id],
                set_=changes,
                where=needs_update,
            )
        )
    # A parent converted to a one-time event also loses its recurring exceptions.
    if removed or standalone:
        if inactive_parents is not None:
            inactive_parents.update(removed, standalone)
        await db.execute(
            delete(Event)
            .where(
                Event.account_id == account.id,
                or_(
                    Event.google_id.in_(removed),
                    Event.resource["recurringEventId"].astext.in_(removed + standalone),
                ),
            )
            .execution_options(synchronize_session=False)
        )


def page_tokens(page: dict) -> tuple[str | None, str | None]:
    """Only the final page can supply a new cursor. Reject ambiguous snapshots."""
    next_page = page.get("nextPageToken")
    next_sync = page.get("nextSyncToken")
    if next_sync is None and isinstance(next_page, str) and next_page:
        return next_page, None
    if next_page is None and isinstance(next_sync, str) and next_sync:
        return None, next_sync
    raise GoogleError(502, "Expected one Google page token or sync token")


async def pull(db: AsyncSession, account: Account, google: Google, token: str | None) -> str:
    params = {"showDeleted": "true", "singleEvents": "false", "maxResults": "1000"}
    # Reconcile full snapshots in place so a new cursor never changes surviving local IDs.
    full_sync_id = None if token else uuid4()
    if token:
        params["syncToken"] = token
    seen_pages: set[str] = set()
    received = 0

    inactive_parents: set[str] = set()
    while True:
        page = await google.events(account, "GET", params=params)
        items = page.get("items", [])
        if not isinstance(items, list):
            raise GoogleError(502, "Invalid Google event page")
        next_page, next_sync = page_tokens(page)
        await apply_events(
            db, account, items, inactive_parents=inactive_parents, full_sync_id=full_sync_id
        )
        received += len(items)
        if next_sync is not None:
            break
        assert next_page is not None
        if next_page in seen_pages:
            raise GoogleError(502, "Google repeated a page token")
        seen_pages.add(next_page)
        params["pageToken"] = next_page

    if full_sync_id is not None:
        await db.execute(
            delete(Event).where(
                Event.account_id == account.id,
                Event.full_sync_id.is_distinct_from(full_sync_id),
            )
        )
    if received or full_sync_id is not None:
        logger.info(
            "Calendar pull account=%s full=%s pages=%d items=%d",
            account.id,
            full_sync_id is not None,
            len(seen_pages) + 1,
            received,
        )
    return next_sync


async def pull_with_recovery(db: AsyncSession, account: Account, google: Google) -> str:
    """Discard a failed incremental pull before attempting one full snapshot."""
    cursor = account.sync_token
    try:
        async with db.begin_nested():
            return await pull(db, account, google, cursor)
    except GoogleError as exc:
        if exc.status != 410 or not cursor:
            raise
    await db.refresh(account)
    logger.info("Expired cursor, rebuilding snapshot for account=%s", account.id)
    async with db.begin_nested():
        return await pull(db, account, google, None)


async def synchronize(db: AsyncSession, account: Account, google: Google) -> None:
    """Roll back incomplete pulls, but let the caller commit retry information."""
    interval = google.settings.sync_interval_seconds
    try:
        account.sync_token = await pull_with_recovery(db, account, google)
    except Exception as exc:
        # A rolled-back refresh inside the savepoint can expire ORM attributes.
        await db.refresh(account)
        account.failures += 1
        account.last_error = str(exc) if isinstance(exc, GoogleError) else "Sync failed"
        delay = min(2 ** min(account.failures, 8) * interval, max(interval, 900))
        if isinstance(exc, GoogleError) and exc.status == 401:
            account.next_sync_at = None  # Wait for a new authorization.
        else:
            account.next_sync_at = datetime.now(UTC) + timedelta(seconds=delay)
        raise

    account.last_synced_at = datetime.now(UTC)
    account.next_sync_at = account.last_synced_at + timedelta(seconds=interval)
    account.failures = 0
    account.last_error = None


async def process_due(sessions: async_sessionmaker[AsyncSession], google: Google) -> bool:
    """Claim one due calendar. Other workers can process different accounts concurrently."""
    async with sessions.begin() as db:
        account = await db.scalar(
            select(Account)
            .where(Account.next_sync_at <= func.now())
            .order_by(Account.next_sync_at)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if account is None:
            return False
        try:
            await synchronize(db, account, google)
        except Exception as exc:
            logger.warning(
                "Sync failed for %s (%s): %s", account.id, type(exc).__name__, account.last_error
            )
        return True


async def poll(sessions: async_sessionmaker[AsyncSession], google: Google) -> None:
    while True:
        try:
            if not await process_due(sessions, google):
                await asyncio.sleep(1)
        except Exception as exc:
            logger.error("Calendar worker unavailable (%s)", type(exc).__name__)
            await asyncio.sleep(5)
