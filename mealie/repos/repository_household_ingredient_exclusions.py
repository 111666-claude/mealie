from uuid import UUID

import sqlalchemy as sa
from pydantic import UUID4

from mealie.db.models.household.household import Household
from mealie.db.models.recipe.ingredient import (
    IngredientFoodModel,
    households_to_excluded_ingredient_foods,
)
from mealie.schema.recipe.recipe_ingredient import IngredientFoodSummary


class RepositoryHouseholdIngredientExclusions:
    """
    Manages one household's hard ingredient exclusion list.

    The data lives in the `households_to_excluded_ingredient_foods` association table. This
    repo validates every food against the household's group: a food id from another group is
    ignored rather than written, so exclusions can only reference foods the household's
    recipes can actually use.
    """

    def __init__(self, session, group_id: UUID4 | None, household_id: UUID4 | None) -> None:
        self.session = session
        self.group_id = group_id
        self.household_id = household_id

    def _household(self) -> Household:
        if self.group_id is None or self.household_id is None:
            raise LookupError("ingredient exclusions require a group and household scope")
        household = self.session.get(Household, self.household_id)
        if household is None or household.group_id != self.group_id:
            raise LookupError(f"household {self.household_id} not found in group {self.group_id}")
        return household

    def get_excluded_foods(self) -> list[IngredientFoodModel]:
        """All foods the household currently excludes, ordered by name for stable output."""

        stmt = (
            sa.select(IngredientFoodModel)
            .join(
                households_to_excluded_ingredient_foods,
                households_to_excluded_ingredient_foods.c.food_id == IngredientFoodModel.id,
            )
            .where(households_to_excluded_ingredient_foods.c.household_id == self.household_id)
            .order_by(IngredientFoodModel.name_normalized)
        )
        return list(self.session.execute(stmt).scalars().all())

    def get_excluded_food_ids(self) -> set[UUID]:
        stmt = sa.select(households_to_excluded_ingredient_foods.c.food_id).where(
            households_to_excluded_ingredient_foods.c.household_id == self.household_id
        )
        return set(self.session.execute(stmt).scalars().all())

    def _resolve_group_foods(self, food_ids: list[UUID4]) -> list[IngredientFoodModel]:
        if not food_ids:
            return []

        stmt = sa.select(IngredientFoodModel).where(
            IngredientFoodModel.group_id == self.group_id,
            IngredientFoodModel.id.in_(list(set(food_ids))),
        )
        return list(self.session.execute(stmt).scalars().all())

    def add(self, food_ids: list[UUID4]) -> list[IngredientFoodSummary]:
        """Adds foods to the exclusion list. Foods already listed or foreign to the group are ignored."""

        household = self._household()
        foods = self._resolve_group_foods(food_ids)

        existing_ids = {food.id for food in household.excluded_ingredient_foods}
        for food in foods:
            if food.id not in existing_ids:
                household.excluded_ingredient_foods.append(food)
                existing_ids.add(food.id)

        self.session.commit()
        return [IngredientFoodSummary.model_validate(food) for food in self.get_excluded_foods()]

    def remove(self, food_id: UUID4) -> list[IngredientFoodSummary]:
        """Removes one food from the exclusion list. Removing a food that isn't listed is a no-op."""

        household = self._household()
        household.excluded_ingredient_foods = [
            food for food in household.excluded_ingredient_foods if food.id != food_id
        ]
        self.session.commit()
        return [IngredientFoodSummary.model_validate(food) for food in self.get_excluded_foods()]

    def replace(self, food_ids: list[UUID4]) -> list[IngredientFoodSummary]:
        """Replaces the whole list. Unknown or foreign-group ids are dropped; an empty list clears it."""

        household = self._household()
        household.excluded_ingredient_foods = self._resolve_group_foods(food_ids)
        self.session.commit()
        return [IngredientFoodSummary.model_validate(food) for food in self.get_excluded_foods()]
