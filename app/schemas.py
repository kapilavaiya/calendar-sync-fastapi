from datetime import UTC, datetime, time
from datetime import date as Date
from typing import Annotated, Literal, Self
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import (
    AliasChoices,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Timed(Input):
    dateTime: AwareDatetime
    timeZone: str | None = None

    @field_validator("timeZone")
    @classmethod
    def known_zone(cls, value: str | None) -> str | None:
        if value is not None:
            try:
                ZoneInfo(value)
            except (ZoneInfoNotFoundError, ValueError) as exc:
                raise ValueError("Expected an IANA time zone") from exc
        return value


class AllDay(Input):
    date: Date


When = Timed | AllDay
Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class Recurrence(Input):
    """Repeat from the first start. Omit count and until for an open-ended series."""

    frequency: Literal["daily", "weekly", "monthly"]
    interval: int = Field(default=1, ge=1, strict=True, description="Repeat every N periods")
    count: int | None = Field(
        default=None, ge=1, strict=True, description="Occurrences including the first event"
    )
    until: Date | None = Field(default=None, description="Inclusive last date in the series zone")

    @field_validator("frequency", mode="before")
    @classmethod
    def normalize_frequency(cls, value):
        return value.lower() if isinstance(value, str) else value

    @model_validator(mode="after")
    def one_end_condition(self) -> Self:
        if self.count is not None and self.until is not None:
            raise ValueError("Choose either count or until")
        return self

    def rrule(self, start: When, zone: ZoneInfo | None) -> str:
        rule = f"RRULE:FREQ={self.frequency.upper()};INTERVAL={self.interval}"
        if self.count is not None:
            return f"{rule};COUNT={self.count}"
        if self.until is None:
            return rule
        if isinstance(start, AllDay):
            first = start.date
            until = self.until.strftime("%Y%m%d")
        else:
            if zone is None:
                raise ValueError("A timed series requires an IANA timeZone")
            first = start.dateTime.astimezone(zone).date()
            # Apply the offset on the last date, which may differ from the first due to DST.
            last = datetime.combine(self.until, time(23, 59, 59), tzinfo=zone)
            until = last.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
        if self.until < first:
            raise ValueError("until cannot precede the first occurrence")
        return f"{rule};UNTIL={until}"


def check_period(start: When, end: When) -> None:
    if isinstance(start, AllDay) and isinstance(end, AllDay):
        valid = end.date > start.date
    elif isinstance(start, Timed) and isinstance(end, Timed):
        valid = end.dateTime > start.dateTime
    else:
        raise ValueError("start and end must both use date or both use dateTime")
    if not valid:
        raise ValueError("end must be after start")


class EventCreate(Input):
    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "summary": "Team planning",
                    "description": "Review priorities",
                    "start": {"dateTime": "2027-04-21T10:00:00+05:30", "timeZone": "Asia/Kolkata"},
                    "end": {"dateTime": "2027-04-21T11:00:00+05:30", "timeZone": "Asia/Kolkata"},
                    "location": "Studio",
                    "recurrence": {"frequency": "weekly", "interval": 2, "count": 6},
                }
            ]
        }
    )

    summary: Title = Field(
        validation_alias=AliasChoices("summary", "title"), description="Event title"
    )
    description: str | None = None
    location: str | None = None
    start: When
    end: When
    recurrence: Recurrence | None = None
    visibility: Literal["default", "private"] | None = None

    @model_validator(mode="after")
    def valid_period(self) -> Self:
        check_period(self.start, self.end)
        return self


class EventPatch(Input):
    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {"summary": "Updated planning", "recurrence": {"frequency": "monthly", "count": 4}}
            ]
        }
    )

    summary: Title | None = Field(
        default=None, validation_alias=AliasChoices("summary", "title"), description="Event title"
    )
    description: str | None = None
    location: str | None = None
    start: When | None = None
    end: When | None = None
    recurrence: Recurrence | None = Field(
        default=None, description="Replace the whole rule. Omit to keep it, or send null to clear."
    )

    @model_validator(mode="after")
    def valid_patch(self) -> Self:
        if not self.model_fields_set:
            raise ValueError("Supply at least one change")
        for key in ("summary", "start", "end"):
            if key in self.model_fields_set and getattr(self, key) is None:
                raise ValueError(f"{key} cannot be null")
        if self.start and self.end:
            check_period(self.start, self.end)
        return self


class GoogleEvent(BaseModel):
    """The complete Google event, including fields not editable through this API."""

    model_config = ConfigDict(extra="allow")
    id: str = Field(min_length=1, description="Google Calendar event ID")
    etag: str
    status: str
    summary: str | None = None
    description: str | None = None
    location: str | None = None
    start: dict | None = None
    end: dict | None = None
    recurrence: list[str] | None = Field(
        default=None, description="Google's native recurrence rules"
    )
    recurringEventId: str | None = Field(
        default=None, description="Parent ID of a changed occurrence"
    )


class InstancePage(BaseModel):
    items: list[GoogleEvent]
    next_page_token: str | None = None


class EventRead(GoogleEvent):
    local_id: UUID = Field(description="Stable local event UUID, accepted in event URLs")


class AccessToken(BaseModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"
    expires_in: int


class SyncStatus(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    last_synced_at: datetime | None
    next_sync_at: datetime | None
    failures: int
    last_error: str | None
