"""add household daily digest

Revision ID: b7d2f4a91c03
Revises: a136609cde0f
Create Date: 2026-12-07 00:00:00.000000

"""

import sqlalchemy as sa
from alembic import op

import mealie.db.migration_types

# revision identifiers, used by Alembic.
revision = "b7d2f4a91c03"
down_revision: str | None = "a136609cde0f"
branch_labels: str | tuple[str, ...] | None = None
depends_on: str | tuple[str, ...] | None = None


def upgrade():
    # Recipient timezone for per-user local-day bucketing of digest events.
    with op.batch_alter_table("users", schema=None) as batch_op:
        batch_op.add_column(sa.Column("timezone", sa.String(length=64), nullable=True))

    # Household digest configuration.
    with op.batch_alter_table("household_preferences", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "daily_digest_enabled",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            )
        )
        batch_op.add_column(sa.Column("daily_digest_time", sa.Time(), nullable=True))

    # Durable append-only log of digestable bus events.
    op.create_table(
        "digest_events",
        sa.Column("id", mealie.db.migration_types.GUID(), nullable=False),
        sa.Column("group_id", mealie.db.migration_types.GUID(), nullable=False),
        sa.Column("household_id", mealie.db.migration_types.GUID(), nullable=False),
        sa.Column("event_id", sa.String(length=36), nullable=False),
        sa.Column("event_type", sa.String(length=64), nullable=False),
        sa.Column("document_type", sa.String(length=64), nullable=False),
        sa.Column("operation", sa.String(length=16), nullable=False),
        sa.Column("object_type", sa.String(length=32), nullable=False),
        sa.Column("object_key", sa.String(length=255), nullable=False),
        sa.Column("object_id", sa.String(length=64), nullable=True),
        sa.Column("object_name", sa.String(length=255), nullable=True),
        sa.Column("object_slug", sa.String(length=255), nullable=True),
        sa.Column("object_date", sa.Date(), nullable=True),
        sa.Column("occurred_at", mealie.db.migration_types.NaiveDateTime(), nullable=False),
        sa.Column("actor_user_id", mealie.db.migration_types.GUID(), nullable=True),
        sa.Column("actor_name", sa.String(length=255), nullable=True),
        sa.Column("created_at", mealie.db.migration_types.NaiveDateTime(), nullable=True),
        sa.Column("update_at", mealie.db.migration_types.NaiveDateTime(), nullable=True),
        sa.ForeignKeyConstraint(["group_id"], ["groups.id"]),
        sa.ForeignKeyConstraint(["household_id"], ["households.id"]),
        sa.ForeignKeyConstraint(["actor_user_id"], ["users.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("event_id", "object_key", name="uq_digest_events_event_object"),
    )
    with op.batch_alter_table("digest_events", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_digest_events_group_id"), ["group_id"], unique=False)
        batch_op.create_index(batch_op.f("ix_digest_events_household_id"), ["household_id"], unique=False)
        batch_op.create_index(batch_op.f("ix_digest_events_event_id"), ["event_id"], unique=False)
        batch_op.create_index(batch_op.f("ix_digest_events_occurred_at"), ["occurred_at"], unique=False)
        batch_op.create_index(batch_op.f("ix_digest_events_created_at"), ["created_at"], unique=False)
        batch_op.create_index("ix_digest_events_household_occurred", ["household_id", "occurred_at"], unique=False)
        batch_op.create_index("ix_digest_events_household_object", ["household_id", "object_key"], unique=False)

    # Per-recipient, per-date delivery ledger (the unique key prevents duplicate emails).
    op.create_table(
        "digest_send_records",
        sa.Column("id", mealie.db.migration_types.GUID(), nullable=False),
        sa.Column("user_id", mealie.db.migration_types.GUID(), nullable=False),
        sa.Column("household_id", mealie.db.migration_types.GUID(), nullable=False),
        sa.Column("digest_date", sa.Date(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("email_to", sa.String(length=255), nullable=True),
        sa.Column("subject", sa.String(length=255), nullable=True),
        sa.Column("event_count", sa.Integer(), nullable=False),
        sa.Column("item_count", sa.Integer(), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("sent_at", mealie.db.migration_types.NaiveDateTime(), nullable=True),
        sa.Column("last_attempt_at", mealie.db.migration_types.NaiveDateTime(), nullable=True),
        sa.Column("created_at", mealie.db.migration_types.NaiveDateTime(), nullable=True),
        sa.Column("update_at", mealie.db.migration_types.NaiveDateTime(), nullable=True),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"]),
        sa.ForeignKeyConstraint(["household_id"], ["households.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", "digest_date", name="uq_digest_send_records_user_date"),
    )
    with op.batch_alter_table("digest_send_records", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_digest_send_records_user_id"), ["user_id"], unique=False)
        batch_op.create_index(batch_op.f("ix_digest_send_records_household_id"), ["household_id"], unique=False)
        batch_op.create_index(batch_op.f("ix_digest_send_records_digest_date"), ["digest_date"], unique=False)
        batch_op.create_index(batch_op.f("ix_digest_send_records_created_at"), ["created_at"], unique=False)
        batch_op.create_index("ix_digest_send_records_household_date", ["household_id", "digest_date"], unique=False)


def downgrade():
    with op.batch_alter_table("digest_send_records", schema=None) as batch_op:
        batch_op.drop_index("ix_digest_send_records_household_date")
        batch_op.drop_index(batch_op.f("ix_digest_send_records_created_at"))
        batch_op.drop_index(batch_op.f("ix_digest_send_records_digest_date"))
        batch_op.drop_index(batch_op.f("ix_digest_send_records_household_id"))
        batch_op.drop_index(batch_op.f("ix_digest_send_records_user_id"))
    op.drop_table("digest_send_records")

    with op.batch_alter_table("digest_events", schema=None) as batch_op:
        batch_op.drop_index("ix_digest_events_household_object")
        batch_op.drop_index("ix_digest_events_household_occurred")
        batch_op.drop_index(batch_op.f("ix_digest_events_created_at"))
        batch_op.drop_index(batch_op.f("ix_digest_events_occurred_at"))
        batch_op.drop_index(batch_op.f("ix_digest_events_event_id"))
        batch_op.drop_index(batch_op.f("ix_digest_events_household_id"))
        batch_op.drop_index(batch_op.f("ix_digest_events_group_id"))
    op.drop_table("digest_events")

    with op.batch_alter_table("household_preferences", schema=None) as batch_op:
        batch_op.drop_column("daily_digest_time")
        batch_op.drop_column("daily_digest_enabled")

    with op.batch_alter_table("users", schema=None) as batch_op:
        batch_op.drop_column("timezone")
