"""Create Google account and calendar event tables."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "accounts",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("google_subject", sa.String(), nullable=False, unique=True),
        sa.Column("api_token_hash", sa.LargeBinary(), nullable=False, unique=True),
        sa.Column("api_token_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("encrypted_access_token", sa.LargeBinary(), nullable=False),
        sa.Column("encrypted_refresh_token", sa.LargeBinary(), nullable=False),
        sa.Column("access_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("sync_token", sa.String()),
        sa.Column("last_synced_at", sa.DateTime(timezone=True)),
        sa.Column("next_sync_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("failures", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_error", sa.String()),
    )
    op.create_index("ix_accounts_next_sync_at", "accounts", ["next_sync_at"])
    op.create_table(
        "events",
        sa.Column(
            "account_id",
            sa.Uuid(),
            sa.ForeignKey("accounts.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("google_id", sa.String(), primary_key=True),
        sa.Column("resource", JSONB(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("events")
    op.drop_table("accounts")
