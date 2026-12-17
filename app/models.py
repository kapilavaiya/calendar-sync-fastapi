from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import DateTime, ForeignKey, Index, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    type_annotation_map = {datetime: DateTime(timezone=True)}


class Account(Base):
    __tablename__ = "accounts"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    google_subject: Mapped[str] = mapped_column(unique=True)
    api_token_hash: Mapped[bytes] = mapped_column(unique=True)
    api_token_expires_at: Mapped[datetime]
    encrypted_access_token: Mapped[bytes]
    encrypted_refresh_token: Mapped[bytes]
    access_expires_at: Mapped[datetime]

    sync_token: Mapped[str | None]
    last_synced_at: Mapped[datetime | None]
    next_sync_at: Mapped[datetime | None] = mapped_column(server_default=func.now(), index=True)
    failures: Mapped[int] = mapped_column(server_default="0")
    last_error: Mapped[str | None]


class Event(Base):
    __tablename__ = "events"
    __table_args__ = (UniqueConstraint("local_id", name="uq_events_local_id"),)

    account_id: Mapped[UUID] = mapped_column(
        ForeignKey("accounts.id", ondelete="CASCADE"), primary_key=True
    )
    google_id: Mapped[str] = mapped_column(primary_key=True)
    local_id: Mapped[UUID] = mapped_column(server_default=func.gen_random_uuid())
    # Only a completed full import may prune entries missing from its snapshot.
    full_sync_id: Mapped[UUID | None]
    # Preserve Google's complete representation, including recurrence, reminders and time zones.
    resource: Mapped[dict[str, Any]] = mapped_column(JSONB)


Index("ix_events_account_series", Event.account_id, Event.resource["recurringEventId"].astext)
