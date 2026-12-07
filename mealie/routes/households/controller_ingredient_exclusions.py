from functools import cached_property

from fastapi import status
from pydantic import UUID4

from mealie.repos.repository_household_ingredient_exclusions import (
    RepositoryHouseholdIngredientExclusions,
)
from mealie.routes._base.base_controllers import BaseUserController
from mealie.routes._base.controller import controller
from mealie.routes._base.permissions import Perm, require
from mealie.routes._base.routers import UserAPIRouter
from mealie.schema.household.ingredient_exclusions import (
    HouseholdIngredientExclusionCreate,
    HouseholdIngredientExclusionsOut,
)
from mealie.schema.recipe.recipe_ingredient import IngredientFoodSummary

router = UserAPIRouter(prefix="/households/ingredient-exclusions", tags=["Households: Ingredient Exclusions"])


@controller(router)
class HouseholdIngredientExclusionsController(BaseUserController):
    @cached_property
    def repo(self) -> RepositoryHouseholdIngredientExclusions:
        return self.repos.household_ingredient_exclusions

    def _out(self) -> HouseholdIngredientExclusionsOut:
        return HouseholdIngredientExclusionsOut(
            excluded_foods=[IngredientFoodSummary.model_validate(food) for food in self.repo.get_excluded_foods()]
        )

    @router.get("", response_model=HouseholdIngredientExclusionsOut)
    def get_all(self):
        """Returns the household's hard ingredient exclusion list."""
        return self._out()

    @router.post(
        "",
        response_model=HouseholdIngredientExclusionsOut,
        status_code=status.HTTP_201_CREATED,
        dependencies=[require(Perm.HOUSEHOLD_MANAGE)],
    )
    def add_exclusions(self, data: HouseholdIngredientExclusionCreate):
        """Adds foods to the household's hard exclusion list."""
        self.repo.add(data.food_ids)
        return self._out()

    @router.put(
        "",
        response_model=HouseholdIngredientExclusionsOut,
        dependencies=[require(Perm.HOUSEHOLD_MANAGE)],
    )
    def replace_exclusions(self, data: HouseholdIngredientExclusionCreate):
        """Replaces the household's whole hard exclusion list (an empty list clears it)."""
        self.repo.replace(data.food_ids)
        return self._out()

    @router.delete(
        "/{food_id}",
        response_model=HouseholdIngredientExclusionsOut,
        dependencies=[require(Perm.HOUSEHOLD_MANAGE)],
    )
    def delete_exclusion(self, food_id: UUID4):
        """Removes one food from the household's hard exclusion list."""
        self.repo.remove(food_id)
        return self._out()
