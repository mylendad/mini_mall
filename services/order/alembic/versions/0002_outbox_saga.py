"""order_outbox and processed_events tables

Revision ID: 0002_outbox_saga
Revises: 0001_orders
Create Date: 2026-11-20

"""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

from alembic import op

# revision identifiers, used by Alembic.
revision = "0002_outbox_saga"
down_revision = "0001_orders"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "order_outbox",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("event_id", UUID(as_uuid=True), nullable=False),
        sa.Column("topic", sa.String(64), nullable=False),
        sa.Column("envelope", JSONB, nullable=False),
        sa.Column("status", sa.String(32), nullable=False, server_default="pending"),
        sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_order_outbox_event_id", "order_outbox", ["event_id"], unique=True
    )
    op.create_index(
        "ix_order_outbox_status_created_at", "order_outbox", ["status", "created_at"]
    )
    op.create_index(
        "ix_order_outbox_processed_at", "order_outbox", ["processed_at"]
    )

    op.create_table(
        "processed_events",
        sa.Column("event_id", UUID(as_uuid=True), primary_key=True),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("processed_events")
    op.drop_index("ix_order_outbox_processed_at", table_name="order_outbox")
    op.drop_index("ix_order_outbox_status_created_at", table_name="order_outbox")
    op.drop_index("ix_order_outbox_event_id", table_name="order_outbox")
    op.drop_table("order_outbox")
