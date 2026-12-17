"""Expand Google series on demand. Only changed instances enter the local mirror."""

from typing import Annotated

from fastapi import APIRouter, HTTPException, Query
from pydantic import AwareDatetime, ValidationError

from app.dependencies import DB, CurrentAccount, GoogleClient
from app.events import IfMatch, event_body, local_event, modify
from app.google import GoogleError
from app.schemas import EventPatch, EventRead, GoogleEvent, InstancePage

router = APIRouter(prefix="/events/{event_id}/instances", tags=["Occurrences"])


async def series_id(db: DB, account: CurrentAccount, event_id: str) -> str:
    parent = await local_event(db, account, event_id)
    if not parent.recurrence:
        raise HTTPException(422, "Use the ID of a recurring series")
    return parent.id


def validate_instance(item: dict, parent: str) -> GoogleEvent:
    try:
        instance = GoogleEvent.model_validate(item)
    except ValidationError as exc:
        raise GoogleError(502, "Incomplete Google Calendar occurrence") from exc
    if instance.recurringEventId != parent or not item.get("originalStartTime"):
        raise HTTPException(404, "Occurrence does not belong to this series")
    return instance


@router.get("", response_model_exclude_unset=True)
async def list_instances(
    event_id: str,
    db: DB,
    account: CurrentAccount,
    google: GoogleClient,
    time_min: AwareDatetime | None = None,
    time_max: AwareDatetime | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
    page_token: str | None = None,
) -> InstancePage:
    """Read one live page from Google. Use an item's id to edit just that occurrence."""
    if time_min and time_max and time_max <= time_min:
        raise HTTPException(422, "time_max must be after time_min")
    # This GET can also refresh the account's OAuth token.
    await db.refresh(account, with_for_update=True)
    parent = await series_id(db, account, event_id)
    params = {"maxResults": str(limit), "showDeleted": "false"}
    if time_min:
        params["timeMin"] = time_min.isoformat()
    if time_max:
        params["timeMax"] = time_max.isoformat()
    if page_token:
        params["pageToken"] = page_token
    page = await google.events(account, "GET", event_id=parent, instances=True, params=params)
    items = page.get("items", [])
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise GoogleError(502, "Invalid Google Calendar instance page")
    instances = [
        validate_instance(item, parent) for item in items if item.get("status") != "cancelled"
    ]
    await db.commit()
    return InstancePage(items=instances, next_page_token=page.get("nextPageToken"))


async def load_instance(
    db: DB, account: CurrentAccount, google: GoogleClient, event_id: str, instance_id: str
) -> dict:
    parent = await series_id(db, account, event_id)
    item = await google.events(account, "GET", event_id=instance_id)
    if item.get("status") == "cancelled" or item.get("id") != instance_id:
        raise HTTPException(404, "Occurrence not found")
    validate_instance(item, parent)
    return item


@router.patch("/{instance_id}", response_model_exclude_unset=True)
async def update_instance(
    event_id: str,
    instance_id: str,
    data: EventPatch,
    db: DB,
    account: CurrentAccount,
    google: GoogleClient,
    if_match: IfMatch = None,
) -> EventRead:
    """Modify one occurrence using its Google instance ID and optional If-Match ETag."""
    item = await load_instance(db, account, google, event_id, instance_id)
    result = await modify(db, account, google, item, if_match, event_body(data, item))
    assert result is not None
    return result


@router.delete("/{instance_id}", status_code=204)
async def delete_instance(
    event_id: str,
    instance_id: str,
    db: DB,
    account: CurrentAccount,
    google: GoogleClient,
    if_match: IfMatch = None,
) -> None:
    """Cancel one occurrence while keeping the parent series and other dates."""
    item = await load_instance(db, account, google, event_id, instance_id)
    await modify(db, account, google, item, if_match, None)
