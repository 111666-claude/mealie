"""add shopping list cleanup batches with undo window

Revision ID: b7e4c1a9d2f3
Revises: a136609cde0f
Create Date: 2026-12-07 00:00:00.000000

Shopping list cleanups (manual and scheduled) now archive removed items into a cleanup batch for a
configurable undo window instead of hard-deleting them. This adds the batch table, the archived item
table and its recipe-reference/extras snapshot tables.
"""

import sqlalchemy as sa
from alembic import op

from mealie.db.models._model_utils.guid import GUID

# revision identifiers, used by Alembic.
revision = "b7e4c1a9d2f3"
down_revision: str | None = "a136609cde0f"
branch_labels: str | tuple[str, ...] | None = None
depends_on: str | tuple[str, ...] | None = None


batch_status = sa.Enum(
    "pending",
    "restored",
    "purged",
    name="shoppinglistcleanupbatchstatus",
    native_enum=False,
    length=32,
)
archived_item_status = sa.Enum(
    "archived",
    "restored",
    "skipped_conflict",
    name="archivedshoppinglistitemstatus",
    native_enum=False,
    length=32,
)


def upgrade():
    op.create_table(
        "shopping_list_cleanup_batches",
        sa.Column("id", GUID(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("update_at", sa.DateTime(), nullable=True),
        sa.Column("group_id", GUID(), nullable=False),
        sa.Column("household_id", GUID(), nullable=False),
        sa.Column("shopping_list_id", GUID(), nullable=True),
        sa.Column("shopping_list_name", sa.String(), nullable=True),
        sa.Column("source", sa.String(), nullable=False),
        sa.Column("status", batch_status, nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("restored_at", sa.DateTime(), nullable=True),
        sa.Column("purged_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["group_id"], ["groups.id"]),
        sa.ForeignKeyConstraint(["household_id"], ["households.id"]),
        sa.ForeignKeyConstraint(
            ["shopping_list_id"], ["shopping_lists.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_shopping_list_cleanup_batches_group_id", "shopping_list_cleanup_batches", ["group_id"]
    )
    op.create_index(
        "ix_shopping_list_cleanup_batches_household_id", "shopping_list_cleanup_batches", ["household_id"]
    )
    op.create_index(
        "ix_shopping_list_cleanup_batches_shopping_list_id",
        "shopping_list_cleanup_batches",
        ["shopping_list_id"],
    )
    op.create_index(
        "ix_shopping_list_cleanup_batches_status", "shopping_list_cleanup_batches", ["status"]
    )
    op.create_index(
        "ix_shopping_list_cleanup_batches_expires_at", "shopping_list_cleanup_batches", ["expires_at"]
    )

    op.create_table(
        "archived_shopping_list_items",
        sa.Column("id", GUID(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("update_at", sa.DateTime(), nullable=True),
        sa.Column("batch_id", GUID(), nullable=False),
        sa.Column("group_id", GUID(), nullable=False),
        sa.Column("household_id", GUID(), nullable=False),
        sa.Column("original_item_id", GUID(), nullable=False),
        sa.Column("shopping_list_id", GUID(), nullable=True),
        sa.Column("is_ingredient", sa.Boolean(), nullable=True),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("checked", sa.Boolean(), nullable=True),
        sa.Column("quantity", sa.Float(), nullable=True),
        sa.Column("note", sa.String(), nullable=True),
        sa.Column("is_food", sa.Boolean(), nullable=True),
        sa.Column("unit_id", GUID(), nullable=True),
        sa.Column("food_id", GUID(), nullable=True),
        sa.Column("label_id", GUID(), nullable=True),
        sa.Column("status", archived_item_status, nullable=False),
        sa.ForeignKeyConstraint(["batch_id"], ["shopping_list_cleanup_batches.id"]),
        sa.ForeignKeyConstraint(["group_id"], ["groups.id"]),
        sa.ForeignKeyConstraint(["household_id"], ["households.id"]),
        sa.ForeignKeyConstraint(
            ["shopping_list_id"], ["shopping_lists.id"], ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(["unit_id"], ["ingredient_units.id"]),
        sa.ForeignKeyConstraint(["food_id"], ["ingredient_foods.id"]),
        sa.ForeignKeyConstraint(["label_id"], ["multi_purpose_labels.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    for column in (
        "batch_id",
        "group_id",
        "household_id",
        "original_item_id",
        "shopping_list_id",
        "status",
    ):
        op.create_index(
            f"ix_archived_shopping_list_items_{column}", "archived_shopping_list_items", [column]
        )

    op.create_table(
        "archived_shopping_list_item_recipe_reference",
        sa.Column("id", GUID(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("update_at", sa.DateTime(), nullable=True),
        sa.Column("archived_item_id", GUID(), nullable=False),
        sa.Column("recipe_id", GUID(), nullable=True),
        sa.Column("recipe_quantity", sa.Float(), nullable=False),
        sa.Column("recipe_scale", sa.Float(), nullable=True),
        sa.Column("recipe_note", sa.String(), nullable=True),
        sa.ForeignKeyConstraint(["archived_item_id"], ["archived_shopping_list_items.id"]),
        sa.ForeignKeyConstraint(["recipe_id"], ["recipes.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_archived_shopping_list_item_recipe_reference_archived_item_id",
        "archived_shopping_list_item_recipe_reference",
        ["archived_item_id"],
    )
    op.create_index(
        "ix_archived_shopping_list_item_recipe_reference_recipe_id",
        "archived_shopping_list_item_recipe_reference",
        ["recipe_id"],
    )

    op.create_table(
        "archived_shopping_list_item_extras",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("update_at", sa.DateTime(), nullable=True),
        sa.Column("archived_item_id", GUID(), nullable=False),
        sa.Column("key_name", sa.String(), nullable=True),
        sa.Column("value", sa.String(), nullable=True),
        sa.ForeignKeyConstraint(["archived_item_id"], ["archived_shopping_list_items.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_archived_shopping_list_item_extras_archived_item_id",
        "archived_shopping_list_item_extras",
        ["archived_item_id"],
    )


def downgrade():
    op.drop_table("archived_shopping_list_item_extras")
    op.drop_table("archived_shopping_list_item_recipe_reference")
    op.drop_table("archived_shopping_list_items")
    op.drop_table("shopping_list_cleanup_batches")
