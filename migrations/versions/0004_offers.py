"""Offer attempts and exclusive rider slot reservations."""

import sqlalchemy as sa
from alembic import op

revision = "0004_offers"
down_revision = "0003_payment_events"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "offers",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("order_id", sa.Uuid(), sa.ForeignKey("orders.id"), nullable=False),
        sa.Column("rider_id", sa.Uuid(), nullable=False),
        sa.Column("slot_number", sa.Integer(), nullable=False),
        sa.Column(
            "state",
            sa.Enum(
                "PENDING",
                "ACCEPTED",
                "EXPIRED",
                "CANCELLED",
                "COMPLETED",
                name="offer_state",
                native_enum=False,
                create_constraint=True,
            ),
            nullable=False,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("accepted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("attempt", sa.Integer(), nullable=False),
        sa.Column("round_no", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(
            ["rider_id", "slot_number"],
            ["rider_slots.rider_id", "rider_slots.slot_number"],
        ),
        sa.UniqueConstraint("order_id", "attempt", name="uq_offer_attempt"),
        sa.UniqueConstraint(
            "order_id", "round_no", "rider_id", name="uq_offer_round_rider"
        ),
        sa.CheckConstraint(
            "round_no >= 1 AND attempt >= round_no", name="offer_sequence"
        ),
        sa.CheckConstraint("expires_at > created_at", name="offer_deadline"),
        sa.CheckConstraint(
            """(accepted_at IS NULL AND state IN ('PENDING','EXPIRED','CANCELLED'))
            OR (accepted_at IS NOT NULL AND state IN ('ACCEPTED','COMPLETED','CANCELLED')
            AND accepted_at >= created_at AND accepted_at < expires_at)""",
            name="offer_acceptance",
        ),
    )
    held = sa.text("state IN ('PENDING', 'ACCEPTED')")
    op.create_index(
        "uq_held_order", "offers", ["order_id"], unique=True, postgresql_where=held
    )
    op.create_index(
        "uq_held_slot",
        "offers",
        ["rider_id", "slot_number"],
        unique=True,
        postgresql_where=held,
    )
    op.create_index(
        "uq_accepted_order",
        "offers",
        ["order_id"],
        unique=True,
        postgresql_where=sa.text("accepted_at IS NOT NULL"),
    )
    op.create_index(
        "ix_pending_deadline",
        "offers",
        ["expires_at"],
        postgresql_where=sa.text("state = 'PENDING'"),
    )


def downgrade() -> None:
    op.drop_table("offers")
