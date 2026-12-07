from pydantic import UUID4

from mealie.schema._mealie import MealieModel
from mealie.schema.recipe.recipe_ingredient import IngredientFoodSummary


class HouseholdIngredientExclusionCreate(MealieModel):
    """Payload for adding one or more foods to the household's hard exclusion list."""

    food_ids: list[UUID4]


class HouseholdIngredientExclusionsOut(MealieModel):
    """The household's full hard exclusion list. Replacing the list replaces every entry."""

    excluded_foods: list[IngredientFoodSummary]
