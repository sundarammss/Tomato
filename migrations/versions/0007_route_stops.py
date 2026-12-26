"""Store a two-order stop sequence against independent offer attempts."""

import sqlalchemy as sa
from alembic import op

revision = "0007_route_stops"
down_revision = "0006_payment_deliveries"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "ix_waiting_orders",
        "orders",
        ["updated_at", "id"],
        postgresql_where=sa.text("status = 'READY' AND rider_id IS NULL"),
    )
    op.create_table(
        "route_stops",
        sa.Column("route_id", sa.Uuid(), primary_key=True),
        sa.Column("position", sa.Integer(), primary_key=True),
        sa.Column("offer_id", sa.Uuid(), sa.ForeignKey("offers.id"), nullable=False),
        sa.Column("pickup", sa.Boolean(), nullable=False),
        sa.CheckConstraint("position BETWEEN 1 AND 4", name="route_position"),
        sa.CheckConstraint("pickup = (position <= 2)", name="route_pickups_first"),
        sa.UniqueConstraint("offer_id", "pickup", name="uq_offer_stop"),
    )


def downgrade() -> None:
    op.drop_table("route_stops")
    op.drop_index("ix_waiting_orders", table_name="orders")
