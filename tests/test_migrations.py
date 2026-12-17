"""Exercise startup, real migration files and autogeneration in disposable schemas."""

import shutil
from datetime import UTC, datetime
from uuid import uuid4

import httpx
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from app.database import ALEMBIC_INI, upgrade_database
from app.main import create_app
from app.models import Account, Base, Event
from tests.google_stub import event


def test_upgrade_populated_v1_on_startup(settings, sessions):
    subject_id = uuid4()
    expected = [event("a"), event("b", recurrence=["RRULE:FREQ=WEEKLY;COUNT=5"])]
    with sessions.begin() as db:
        conn = db.connection()
        assert not sa.inspect(conn).has_table("events")
        config = Config(str(ALEMBIC_INI))
        config.attributes["connection"] = conn
        command.upgrade(config, "0001")
        old = sa.MetaData()
        old.reflect(bind=conn)
        db.execute(
            old.tables["accounts"].insert(),
            {
                "id": subject_id,
                "google_subject": "old",
                "api_token_hash": b"test",
                "api_token_expires_at": datetime.now(UTC),
                "encrypted_access_token": b"access",
                "encrypted_refresh_token": b"refresh",
                "access_expires_at": datetime.now(UTC),
                "sync_token": "saved-cursor",
            },
        )
        db.execute(
            old.tables["events"].insert(),
            [{"account_id": subject_id, "google_id": r["id"], "resource": r} for r in expected],
        )

    with TestClient(create_app(settings, run_worker=False)) as client:
        assert client.get("/health").status_code == 200
    with sessions() as db:
        assert db.get(Account, subject_id).sync_token == "saved-cursor"
        events = list(db.scalars(sa.select(Event).order_by(Event.google_id)))
        assert [e.resource for e in events] == expected
        local_ids = {e.local_id for e in events}
        assert None not in local_ids and len(local_ids) == 2
    upgrade_database(settings.database_url)
    with sessions() as db:
        assert set(db.scalars(sa.select(Event.local_id))) == local_ids


def test_alembic_generates_upgrade_from_changed_orm(settings, sessions, tmp_path, monkeypatch):
    upgrade_database(settings.database_url)

    # A private metadata copy and script directory keep this test out of the real history.
    class TestBase(DeclarativeBase):
        pass

    for table in Base.metadata.sorted_tables:
        table.to_metadata(TestBase.metadata)

    class ExtendedEvent(TestBase):
        __tablename__ = "events"
        __table_args__ = {"extend_existing": True}
        migration_probe: Mapped[str | None] = mapped_column()

    scripts = tmp_path / "migrations"
    shutil.copytree(
        ALEMBIC_INI.parent / "migrations", scripts, ignore=shutil.ignore_patterns("__pycache__")
    )
    config = Config(str(ALEMBIC_INI))
    config.set_main_option("script_location", str(scripts))
    with sessions.begin() as db:
        conn = db.connection()
        config.attributes["connection"] = conn
        command.check(config)
        monkeypatch.setattr(Base, "metadata", ExtendedEvent.metadata)
        revision = command.revision(config, autogenerate=True, message="add test column")
        assert revision is not None
        command.upgrade(config, "head")
        assert "migration_probe" in {c["name"] for c in sa.inspect(conn).get_columns("events")}
        command.check(config)


def test_restart_preserves_session_and_picks_up_incremental_changes(settings, google):
    def application():
        return create_app(settings, transport=httpx.MockTransport(google), run_worker=False)

    with TestClient(application()) as first:
        token = google.login(first)
        google.page(event("retained"), token="before-restart")
        assert first.post("/sync").is_success
        original = first.get("/events/retained").json()

    with TestClient(application()) as restarted:
        restarted.headers["Authorization"] = f"Bearer {token}"
        assert restarted.get("/events/retained").json() == original
        google.page(event("retained", summary="After restart"), token="new")
        assert restarted.post("/sync").is_success
        assert google.requests[-1].url.params["syncToken"] == "before-restart"
        saved = restarted.get("/events/retained").json()
        assert saved["local_id"] == original["local_id"]
        assert saved["summary"] == "After restart"
