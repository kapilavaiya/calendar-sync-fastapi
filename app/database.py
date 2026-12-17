"""Database initialization shared by local, container and test deployments."""

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, pool, text

ALEMBIC_INI = Path(__file__).resolve().parents[1] / "alembic.ini"


def upgrade_database(url: str) -> None:
    """Apply committed revisions before clients or the poller can access the schema."""
    engine = create_engine(url, poolclass=pool.NullPool, hide_parameters=True)
    try:
        with engine.begin() as connection:
            # Parallel Uvicorn processes must not race to install the same migration.
            connection.execute(text("SELECT pg_advisory_xact_lock(hashtext('calendar.alembic'))"))
            config = Config(str(ALEMBIC_INI))
            config.attributes["connection"] = connection
            command.upgrade(config, "head")
    finally:
        engine.dispose()
