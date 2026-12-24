"""Actors, pickup locations and fixed rider capacity."""

import sqlalchemy as sa
from alembic import op

revision = "0001_actors"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "actors",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "role",
            sa.Enum(
                "customer",
                "restaurant",
                "rider",
                "admin",
                name="actor_role",
                native_enum=False,
                create_constraint=True,
            ),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )
    op.create_table(
        "restaurants",
        sa.Column("actor_id", sa.Uuid(), sa.ForeignKey("actors.id"), primary_key=True),
        sa.Column("pickup_lat", sa.Float(), nullable=False),
        sa.Column("pickup_lng", sa.Float(), nullable=False),
        sa.CheckConstraint("pickup_lat BETWEEN -90 AND 90", name="pickup_lat_range"),
        sa.CheckConstraint("pickup_lng BETWEEN -180 AND 180", name="pickup_lng_range"),
    )
    op.create_table(
        "riders",
        sa.Column("actor_id", sa.Uuid(), sa.ForeignKey("actors.id"), primary_key=True),
        sa.Column("capacity", sa.Integer(), nullable=False),
        sa.CheckConstraint("capacity > 0", name="positive_capacity"),
    )
    op.create_table(
        "rider_slots",
        sa.Column(
            "rider_id", sa.Uuid(), sa.ForeignKey("riders.actor_id"), primary_key=True
        ),
        sa.Column("slot_number", sa.Integer(), primary_key=True),
        sa.CheckConstraint("slot_number > 0", name="positive_slot"),
    )


def downgrade() -> None:
    op.drop_table("rider_slots")
    op.drop_table("riders")
    op.drop_table("restaurants")
    op.drop_table("actors")
