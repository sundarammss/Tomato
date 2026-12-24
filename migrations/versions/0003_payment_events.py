"""Deduplicate provider events and enforce one applied payment per order."""

import sqlalchemy as sa
from alembic import op

revision = "0003_payment_events"
down_revision = "0002_orders"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "payment_events",
        sa.Column("event_id", sa.String(255), primary_key=True),
        sa.Column("order_id", sa.Uuid(), sa.ForeignKey("orders.id"), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("amount_paise", sa.BigInteger(), nullable=False),
        sa.Column("applied", sa.Boolean(), nullable=False),
        sa.Column("requires_review", sa.Boolean(), nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "amount_paise BETWEEN 1 AND 999999999999999", name="payment_amount_range"
        ),
    )
    op.create_index("ix_payment_events_order_id", "payment_events", ["order_id"])
    op.create_index(
        "uq_payment_applied",
        "payment_events",
        ["order_id"],
        unique=True,
        postgresql_where=sa.text("applied"),
    )


def downgrade() -> None:
    op.drop_table("payment_events")
