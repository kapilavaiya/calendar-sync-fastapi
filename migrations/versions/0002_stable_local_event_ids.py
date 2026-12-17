"""Assign stable local event IDs and index recurring event lookups."""

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # PostgreSQL generates a separate UUID for each existing row and each new insert.
    op.add_column(
        "events",
        sa.Column(
            "local_id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False
        ),
    )
    op.add_column("events", sa.Column("full_sync_id", sa.Uuid(), nullable=True))
    op.create_unique_constraint("uq_events_local_id", "events", ["local_id"])
    op.create_index(
        "ix_events_account_series",
        "events",
        ["account_id", sa.literal_column("(resource ->> 'recurringEventId')")],
    )


def downgrade() -> None:
    op.drop_index("ix_events_account_series", table_name="events")
    op.drop_constraint("uq_events_local_id", "events", type_="unique")
    op.drop_column("events", "full_sync_id")
    op.drop_column("events", "local_id")
