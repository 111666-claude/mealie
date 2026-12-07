"""
Hard household ingredient exclusions.

A household maintains a list of ingredient foods that must never show up in a recipe the
planner or recipe picker offers it -- e.g. an allergy. Unlike meal plan rules, which only
narrow a query and can be combined freely, exclusions are a hard filter applied on top of
every other condition, and nothing relaxes them when the result set would otherwise be
empty: callers simply get zero recipes back.

A recipe is excluded when it -- or any recipe nested inside it through an ingredient's
`referenced_recipe_id` link, at any depth -- uses one of the household's excluded foods.
The expansion is a recursive CTE rather than in-memory traversal so the filter stays a
single SQL predicate usable inside pagination and random ordering, and so updating the
exclusion list takes effect on the next query: nothing about the result is cached.
"""

from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.orm import aliased

from mealie.db.models.household.household import households_to_excluded_ingredient_foods
from mealie.db.models.recipe.ingredient import RecipeIngredientModel
from mealie.db.models.recipe.recipe import RecipeModel

# Recipe references are validated to be acyclic, but the cap still bounds the work on
# malformed data reachable through older databases or manual edits.
MAX_RECIPE_REFERENCE_DEPTH = 32


def excluded_food_ids_stmt(household_id: UUID) -> sa.Select:
    """The ingredient food ids this household has excluded."""

    return sa.select(households_to_excluded_ingredient_foods.c.food_id).where(
        households_to_excluded_ingredient_foods.c.household_id == household_id
    )


def recipes_using_excluded_foods_stmt(household_id: UUID) -> sa.Select:
    """
    Ids of every recipe that is off-limits to `household_id`: recipes that directly use an
    excluded food, plus recipes that reference such a recipe through nested ingredient links.

    Two CTEs feed each other:
    - `forbidden_recipes` seeds from ingredients carrying an excluded food and expands
      upward through `referenced_recipe_id`, so every parent of a forbidden recipe is
      forbidden too, at any nesting depth.
    """

    # The link table is read through an alias because the recursive term joins it again.
    parent_ingredients = aliased(RecipeIngredientModel)

    excluded_food_ids = excluded_food_ids_stmt(household_id).scalar_subquery()

    # recipe_id is nullable in the schema. A NULL inside the outer NOT IN would make the
    # predicate unknown for every recipe, so NULL ingredient rows are filtered out of both
    # CTE terms rather than allowed to propagate.
    direct_hits = (
        sa.select(RecipeIngredientModel.recipe_id.label("recipe_id"), sa.literal(0).label("depth"))
        .where(
            RecipeIngredientModel.recipe_id.is_not(None),
            RecipeIngredientModel.food_id.in_(excluded_food_ids),
        )
        .distinct()
    )

    forbidden_recipes = direct_hits.cte("forbidden_recipes", recursive=True)

    recursive_parents = (
        sa.select(
            parent_ingredients.recipe_id.label("recipe_id"),
            (forbidden_recipes.c.depth + 1).label("depth"),
        )
        .join(
            forbidden_recipes,
            sa.and_(
                parent_ingredients.referenced_recipe_id == forbidden_recipes.c.recipe_id,
                forbidden_recipes.c.depth < MAX_RECIPE_REFERENCE_DEPTH,
            ),
        )
        .where(parent_ingredients.recipe_id.is_not(None))
        .distinct()
    )

    forbidden_recipes = forbidden_recipes.union_all(recursive_parents)

    return sa.select(forbidden_recipes.c.recipe_id).distinct()


def excluded_recipes_filter(household_id: UUID | None) -> sa.ColumnElement[bool] | None:
    """
    A SQL predicate suitable for `.filter(...)` on a recipe query, or `None` when there is
    no household context (public/explore queries have no exclusions to enforce).

    An empty exclusion list yields a `NOT IN (empty)` predicate, which matches every row
    on both SQLite and PostgreSQL, so the common "no exclusions configured" case needs no
    special-casing.
    """

    if household_id is None:
        return None

    return RecipeModel.id.not_in(recipes_using_excluded_foods_stmt(household_id))
