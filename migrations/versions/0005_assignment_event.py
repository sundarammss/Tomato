"""Link a rider assignment to its offer without changing the READY state."""

import sqlalchemy as sa
from alembic import op

revision = "0005_assignment_event"
down_revision = "0004_offers"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("order_events", sa.Column("assignment_offer_id", sa.Uuid()))
    op.create_foreign_key(
        "assignment_offer", "order_events", "offers", ["assignment_offer_id"], ["id"]
    )
    op.create_check_constraint(
        "assignment_keeps_ready",
        "order_events",
        "assignment_offer_id IS NULL OR (old_status = 'READY' AND new_status = 'READY')",
    )
    op.create_index(
        "uq_order_assignment",
        "order_events",
        ["order_id"],
        unique=True,
        postgresql_where=sa.text("assignment_offer_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_order_assignment", table_name="order_events")
    op.drop_constraint("assignment_keeps_ready", "order_events", type_="check")
    op.drop_constraint("assignment_offer", "order_events", type_="foreignkey")
    op.drop_column("order_events", "assignment_offer_id")
