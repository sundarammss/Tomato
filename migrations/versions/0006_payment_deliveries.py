"""Remember signed deliveries separately from payment effects."""

import sqlalchemy as sa
from alembic import op

revision = "0006_payment_deliveries"
down_revision = "0005_assignment_event"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "payment_deliveries",
        sa.Column("digest", sa.String(64), primary_key=True),
        sa.Column(
            "event_id",
            sa.String(255),
            sa.ForeignKey("payment_events.event_id"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_table("payment_deliveries")
