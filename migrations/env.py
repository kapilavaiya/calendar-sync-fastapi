from alembic import context
from sqlalchemy import create_engine, pool

from app.config import DatabaseSettings
from app.models import Base

config = context.config
metadata = Base.metadata


def migrate(connection):
    context.configure(connection=connection, target_metadata=metadata)
    with context.begin_transaction():
        context.run_migrations()


if context.is_offline_mode():
    context.configure(
        url=DatabaseSettings().database_url, target_metadata=metadata, literal_binds=True
    )
    with context.begin_transaction():
        context.run_migrations()
elif "connection" in config.attributes:
    migrate(config.attributes["connection"])
else:
    engine = create_engine(DatabaseSettings().database_url, poolclass=pool.NullPool)
    with engine.connect() as connection:
        migrate(connection)
