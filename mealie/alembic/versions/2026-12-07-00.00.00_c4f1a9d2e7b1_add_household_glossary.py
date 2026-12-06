"""add household glossary

Revision ID: c4f1a9d2e7b1
Revises: a136609cde0f
Create Date: 2026-12-07 00.00.00

"""

import sqlalchemy as sa
from alembic import op

import mealie.db.migration_types

# revision identifiers, used by Alembic.
revision = "c4f1a9d2e7b1"
down_revision: str | None = "a136609cde0f"
branch_labels: str | tuple[str, ...] | None = None
depends_on: str | tuple[str, ...] | None = None


def upgrade():
    op.create_table(
        "household_glossaries",
        sa.Column("id", mealie.db.migration_types.GUID(), nullable=False),
        sa.Column("group_id", mealie.db.migration_types.GUID(), nullable=False),
        sa.Column("household_id", mealie.db.migration_types.GUID(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_at", mealie.db.migration_types.NaiveDateTime(), nullable=True),
        sa.Column("update_at", mealie.db.migration_types.NaiveDateTime(), nullable=True),
        sa.ForeignKeyConstraint(["group_id"], ["groups.id"]),
        sa.ForeignKeyConstraint(["household_id"], ["households.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("household_id", name="household_glossaries_household_id_key"),
    )
    with op.batch_alter_table("household_glossaries", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_household_glossaries_created_at"), ["created_at"], unique=False)
        batch_op.create_index(batch_op.f("ix_household_glossaries_group_id"), ["group_id"], unique=False)
        batch_op.create_index(batch_op.f("ix_household_glossaries_household_id"), ["household_id"], unique=False)

    op.create_table(
        "household_glossary_entries",
        sa.Column("id", mealie.db.migration_types.GUID(), nullable=False),
        sa.Column("glossary_id", mealie.db.migration_types.GUID(), nullable=False),
        sa.Column("group_id", mealie.db.migration_types.GUID(), nullable=False),
        sa.Column("household_id", mealie.db.migration_types.GUID(), nullable=False),
        sa.Column("source_term", sa.String(length=255), nullable=False),
        sa.Column("source_term_normalized", sa.String(length=255), nullable=False),
        sa.Column("target_term", sa.String(length=255), nullable=False),
        sa.Column("language", sa.String(length=35), nullable=False, server_default=""),
        sa.Column("note", sa.String(length=500), nullable=True),
        sa.Column("position", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", mealie.db.migration_types.NaiveDateTime(), nullable=True),
        sa.Column("update_at", mealie.db.migration_types.NaiveDateTime(), nullable=True),
        sa.ForeignKeyConstraint(["glossary_id"], ["household_glossaries.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["group_id"], ["groups.id"]),
        sa.ForeignKeyConstraint(["household_id"], ["households.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "household_id",
            "source_term_normalized",
            "language",
            name="household_glossary_entries_term_language_key",
        ),
    )
    with op.batch_alter_table("household_glossary_entries", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_household_glossary_entries_created_at"), ["created_at"], unique=False
        )
        batch_op.create_index(batch_op.f("ix_household_glossary_entries_glossary_id"), ["glossary_id"], unique=False)
        batch_op.create_index(batch_op.f("ix_household_glossary_entries_group_id"), ["group_id"], unique=False)
        batch_op.create_index(
            batch_op.f("ix_household_glossary_entries_household_id"), ["household_id"], unique=False
        )
        batch_op.create_index(
            batch_op.f("ix_household_glossary_entries_source_term_normalized"),
            ["source_term_normalized"],
            unique=False,
        )


def downgrade():
    with op.batch_alter_table("household_glossary_entries", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_household_glossary_entries_source_term_normalized"))
        batch_op.drop_index(batch_op.f("ix_household_glossary_entries_household_id"))
        batch_op.drop_index(batch_op.f("ix_household_glossary_entries_group_id"))
        batch_op.drop_index(batch_op.f("ix_household_glossary_entries_glossary_id"))
        batch_op.drop_index(batch_op.f("ix_household_glossary_entries_created_at"))

    op.drop_table("household_glossary_entries")

    with op.batch_alter_table("household_glossaries", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_household_glossaries_household_id"))
        batch_op.drop_index(batch_op.f("ix_household_glossaries_group_id"))
        batch_op.drop_index(batch_op.f("ix_household_glossaries_created_at"))

    op.drop_table("household_glossaries")
