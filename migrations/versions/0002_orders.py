"""Orders, status history and customer-scoped idempotency."""

import sqlalchemy as sa
from alembic import op

revision = "0002_orders"
down_revision = "0001_actors"
branch_labels = None
depends_on = None


def order_status(name: str) -> sa.Enum:
    return sa.Enum(
        "PLACED",
        "ACCEPTED",
        "READY",
        "PICKED_UP",
        "DELIVERED",
        "CANCELLED",
        name=name,
        native_enum=False,
        create_constraint=True,
    )


def upgrade() -> None:
    op.create_table(
        "orders",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("customer_id", sa.Uuid(), sa.ForeignKey("actors.id"), nullable=False),
        sa.Column(
            "restaurant_id",
            sa.Uuid(),
            sa.ForeignKey("restaurants.actor_id"),
            nullable=False,
        ),
        sa.Column("rider_id", sa.Uuid(), sa.ForeignKey("riders.actor_id")),
        sa.Column("delivery_lat", sa.Float(), nullable=False),
        sa.Column("delivery_lng", sa.Float(), nullable=False),
        sa.Column("total_paise", sa.BigInteger(), nullable=False),
        sa.Column("status", order_status("order_status"), nullable=False),
        sa.Column(
            "payment_status",
            sa.Enum(
                "PENDING",
                "PAID",
                name="payment_status",
                native_enum=False,
                create_constraint=True,
            ),
            nullable=False,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "total_paise BETWEEN 1 AND 999999999999999", name="order_total_range"
        ),
        sa.CheckConstraint(
            "delivery_lat BETWEEN -90 AND 90", name="delivery_lat_range"
        ),
        sa.CheckConstraint(
            "delivery_lng BETWEEN -180 AND 180", name="delivery_lng_range"
        ),
        sa.UniqueConstraint("customer_id", "id", name="order_owner"),
    )
    op.create_index(
        "ix_orders_restaurant_status", "orders", ["restaurant_id", "status"]
    )
    op.create_index("ix_orders_rider_id", "orders", ["rider_id"])
    op.create_table(
        "order_events",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("order_id", sa.Uuid(), sa.ForeignKey("orders.id"), nullable=False),
        sa.Column("actor_id", sa.Uuid(), sa.ForeignKey("actors.id"), nullable=False),
        sa.Column("old_status", order_status("event_old_status")),
        sa.Column("new_status", order_status("event_new_status"), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "(old_status IS NULL) = (new_status = 'PLACED')", name="initial_placement"
        ),
    )
    op.create_index("ix_order_events_history", "order_events", ["order_id", "id"])
    op.create_index(
        "uq_order_placement",
        "order_events",
        ["order_id"],
        unique=True,
        postgresql_where=sa.text("old_status IS NULL"),
    )
    op.create_table(
        "order_idempotency",
        sa.Column("customer_id", sa.Uuid(), primary_key=True),
        sa.Column("key", sa.String(255), primary_key=True),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("order_id", sa.Uuid(), nullable=False, unique=True),
        sa.ForeignKeyConstraint(
            ["customer_id", "order_id"],
            ["orders.customer_id", "orders.id"],
            name="idempotency_order_owner",
            deferrable=True,
            initially="DEFERRED",
        ),
        sa.CheckConstraint("length(key) > 0", name="nonempty_order_key"),
    )


def downgrade() -> None:
    op.drop_table("order_idempotency")
    op.drop_table("order_events")
    op.drop_table("orders")
