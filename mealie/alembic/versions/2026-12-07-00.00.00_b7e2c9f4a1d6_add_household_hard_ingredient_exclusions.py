"""add household hard ingredient exclusions

Revision ID: b7e2c9f4a1d6
Revises: a136609cde0f
Create Date: 2026-12-07 00:00:00.000000

"""

import sqlalchemy as sa
from alembic import op

import mealie.db.migration_types

# revision identifiers, used by Alembic.
revision = "b7e2c9f4a1d6"
down_revision: str | None = "a136609cde0f"
branch_labels: str | tuple[str, ...] | None = None
depends_on: str | tuple[str, ...] | None = None


def upgrade():
    op.create_table(
        "households_to_excluded_ingredient_foods",
        sa.Column("household_id", mealie.db.migration_types.GUID(), nullable=True),
        sa.Column("food_id", mealie.db.migration_types.GUID(), nullable=True),
        sa.ForeignKeyConstraint(
            ["food_id"],
            ["ingredient_foods.id"],
        ),
        sa.ForeignKeyConstraint(
            ["household_id"],
            ["households.id"],
        ),
        sa.UniqueConstraint("household_id", "food_id", name="household_id_excluded_food_id_key"),
    )
    with op.batch_alter_table("households_to_excluded_ingredient_foods", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_households_to_excluded_ingredient_foods_food_id"), ["food_id"], unique=False
        )
        batch_op.create_index(
            batch_op.f("ix_households_to_excluded_ingredient_foods_household_id"),
            ["household_id"],
            unique=False,
        )


def downgrade():
    with op.batch_alter_table("households_to_excluded_ingredient_foods", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_households_to_excluded_ingredient_foods_household_id"))
        batch_op.drop_index(batch_op.f("ix_households_to_excluded_ingredient_foods_food_id"))

    op.drop_table("households_to_excluded_ingredient_foods")
