"""
Hard household ingredient exclusions.

Covers the full contract:
- exclusions remove recipes using the food directly, and recipes pulling it in via a nested
  recipe reference at any depth, from both the random meal picker and the rule-based recipe
  picker (recipe pagination with a query filter);
- when every recipe is excluded the endpoints return an empty result instead of relaxing
  the filter;
- two households in one group keep independent exclusion lists, and a change takes effect
  immediately on the next request (there is no result cache that could serve stale picks);
- mutating the list requires HOUSEHOLD_MANAGE and reads are open to any household member;
- foods from another group can never be added.
"""

from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from mealie.schema.recipe.recipe import RecipeDraft
from mealie.schema.recipe.recipe_ingredient import (
    IngredientFoodOut,
    IngredientFoodSave,
    RecipeIngredient,
)
from tests.utils import api_routes
from tests.utils.factories import random_string
from tests.utils.fixture_schemas import TestUser

EXCLUSIONS = api_routes.households_ingredient_exclusions


# A fixed Saturday so no day-specific meal plan rule interferes with the picker.
PLAN_DATE = "2023-02-25"


@pytest.fixture(scope="function")
def foods(unique_user: TestUser) -> dict[str, IngredientFoodOut]:
    db = unique_user.repos

    def make_food() -> IngredientFoodOut:
        return db.ingredient_foods.create(IngredientFoodSave(name=random_string(), group_id=UUID(unique_user.group_id)))

    created = {name: make_food() for name in ("peanut", "almond", "salt")}
    yield created
    for food in created.values():
        try:
            db.ingredient_foods.delete(food.id)
        except Exception:
            pass


def _recipe_with_food(user: TestUser, name: str, food: IngredientFoodOut) -> RecipeDraft:
    return user.repos.recipes.create(
        RecipeDraft(
            user_id=user.user_id,
            group_id=UUID(user.group_id),
            name=name,
            recipe_ingredient=[RecipeIngredient(food=food)],
        )
    )


def _grant_household_manage(user: TestUser) -> None:
    db_user = user.repos.users.get_one(user.user_id)
    assert db_user
    db_user.can_manage_household = True
    user.repos.users.update(db_user.id, db_user)


@pytest.fixture(scope="function")
def four_recipes(unique_user: TestUser, foods: dict[str, IngredientFoodOut]) -> dict[str, RecipeDraft]:
    """
    The fixed four-recipe set:
    - r_peanut uses the peanut food directly;
    - r_almond uses the almond food directly;
    - r_nested does not use peanut itself but references a nested recipe that does;
    - r_safe only uses salt, so it survives every exclusion in these tests.
    """

    db = unique_user.repos
    peanut_sauce = _recipe_with_food(unique_user, random_string(), foods["peanut"])

    r_nested = db.recipes.create(
        RecipeDraft(
            user_id=unique_user.user_id,
            group_id=UUID(unique_user.group_id),
            name=random_string(),
            recipe_ingredient=[
                RecipeIngredient(food=foods["salt"]),
                RecipeIngredient(note="nested peanut sauce", referenced_recipe=peanut_sauce),
            ],
        )
    )

    created = {
        "r_peanut": peanut_sauce,
        "r_almond": _recipe_with_food(unique_user, random_string(), foods["almond"]),
        "r_nested": r_nested,
        "r_safe": _recipe_with_food(unique_user, random_string(), foods["salt"]),
    }

    yield created

    # The user fixture is module-scoped and shared, so recipes created here would otherwise
    # leak into later tests and pollute the group-wide picker with stale picks.
    for recipe in created.values():
        try:
            db.recipes.delete(recipe.slug)
        except Exception:
            pass


def _set_exclusions(api_client: TestClient, user: TestUser, food_ids: list) -> dict:
    response = api_client.put(EXCLUSIONS, json={"food_ids": [str(fid) for fid in food_ids]}, headers=user.token)
    assert response.status_code == 200
    return response.json()


def _random_meal(api_client: TestClient, user: TestUser):
    return api_client.post(
        api_routes.households_mealplans_random,
        json={"date": PLAN_DATE, "entryType": "dinner"},
        headers=user.token,
    )


def _picker_slugs(api_client: TestClient, user: TestUser, query_filter: str | None = None) -> set[str]:
    params = {"perPage": -1, "page": 1}
    if query_filter:
        params["queryFilter"] = query_filter
    response = api_client.get(api_routes.recipes, params=params, headers=user.token)
    assert response.status_code == 200
    return {item["slug"] for item in response.json()["items"]}


def test_exclusion_list_crud_and_validation(
    api_client: TestClient, unique_user: TestUser, foods: dict[str, IngredientFoodOut]
):
    # starts empty
    response = api_client.get(EXCLUSIONS, headers=unique_user.token)
    assert response.status_code == 200
    assert response.json()["excludedFoods"] == []

    # add one
    response = api_client.post(EXCLUSIONS, json={"foodIds": [str(foods["peanut"].id)]}, headers=unique_user.token)
    assert response.status_code == 201
    assert {food["id"] for food in response.json()["excludedFoods"]} == {str(foods["peanut"].id)}

    # adding the same food again does not duplicate it
    response = api_client.post(EXCLUSIONS, json={"foodIds": [str(foods["peanut"].id)]}, headers=unique_user.token)
    assert response.status_code == 201
    assert len(response.json()["excludedFoods"]) == 1

    # replace the whole list
    body = _set_exclusions(api_client, unique_user, [foods["almond"].id, foods["salt"].id])
    assert {food["id"] for food in body["excludedFoods"]} == {
        str(foods["almond"].id),
        str(foods["salt"].id),
    }

    # delete one entry
    response = api_client.delete(f"{EXCLUSIONS}/{foods['salt'].id}", headers=unique_user.token)
    assert response.status_code == 200
    assert {food["id"] for food in response.json()["excludedFoods"]} == {str(foods["almond"].id)}

    # clearing with an empty list
    body = _set_exclusions(api_client, unique_user, [])
    assert body["excludedFoods"] == []


def test_random_meal_respects_direct_and_nested_exclusions(
    api_client: TestClient, unique_user: TestUser, foods, four_recipes
):
    try:
        # without exclusions the picker can return any of the four; exhaust via repeated
        # random calls with distinct seeds until every recipe has shown up once
        seen = set()
        for _ in range(100):
            response = _random_meal(api_client, unique_user)
            assert response.status_code == 200
            seen.add(response.json()["recipe"]["slug"])
            if len(seen) == 4:
                break
        assert seen == {recipe.slug for recipe in four_recipes.values()}

        _set_exclusions(api_client, unique_user, [foods["peanut"].id])

        # the direct peanut recipe and the recipe nesting it can never win; only the
        # almond and salt recipes remain
        allowed_slugs = {four_recipes["r_almond"].slug, four_recipes["r_safe"].slug}
        for _ in range(50):
            response = _random_meal(api_client, unique_user)
            assert response.status_code == 200
            assert response.json()["recipe"]["slug"] in allowed_slugs
    finally:
        _set_exclusions(api_client, unique_user, [])


def test_rule_based_picker_filters_the_same_way(api_client: TestClient, unique_user: TestUser, foods, four_recipes):
    try:
        before = _picker_slugs(api_client, unique_user)
        assert four_recipes["r_nested"].slug in before
        assert four_recipes["r_peanut"].slug in before

        _set_exclusions(api_client, unique_user, [foods["peanut"].id])

        after = _picker_slugs(api_client, unique_user)
        assert four_recipes["r_peanut"].slug not in after
        assert four_recipes["r_nested"].slug not in after
        assert four_recipes["r_almond"].slug in after
        assert four_recipes["r_safe"].slug in after

        # exclusions compose with an ordinary meal-plan rule filter rather than replacing it:
        # ask for salt-using recipes; the nested recipe uses salt but still stays excluded
        salt_filter = f'recipe_ingredient.food.id = "{foods["salt"].id}"'
        with_rule = _picker_slugs(api_client, unique_user, query_filter=salt_filter)
        assert four_recipes["r_nested"].slug not in with_rule
        assert four_recipes["r_safe"].slug in with_rule
    finally:
        _set_exclusions(api_client, unique_user, [])


def test_no_options_returns_empty_without_relaxing(api_client: TestClient, unique_user: TestUser, foods, four_recipes):
    all_food_ids = [food.id for food in foods.values()]
    try:
        _set_exclusions(api_client, unique_user, all_food_ids)

        # every recipe (including the nested one) uses one of the excluded foods, so the
        # random endpoint must 404 rather than fall back to a forbidden recipe
        response = _random_meal(api_client, unique_user)
        assert response.status_code == 404

        # the paginated picker reports an empty page
        assert _picker_slugs(api_client, unique_user) == set()
    finally:
        _set_exclusions(api_client, unique_user, [])


def test_two_households_keep_independent_lists_and_changes_apply_immediately(
    api_client: TestClient, unique_user: TestUser, h2_user: TestUser, foods, four_recipes
):
    # h2_user is created without any manage flag, so grant it for its own household
    _grant_household_manage(h2_user)
    try:
        # household 1 bans peanut; household 2 has no exclusions yet
        _set_exclusions(api_client, unique_user, [foods["peanut"].id])

        h1_picker = _picker_slugs(api_client, unique_user)
        assert four_recipes["r_peanut"].slug not in h1_picker
        assert four_recipes["r_nested"].slug not in h1_picker

        # household 2 still sees everything: its list is independent
        h2_picker = _picker_slugs(api_client, h2_user)
        assert four_recipes["r_peanut"].slug in h2_picker
        assert four_recipes["r_nested"].slug in h2_picker

        # household 2 now bans almond; household 1's set is untouched
        _set_exclusions(api_client, h2_user, [foods["almond"].id])
        h2_picker = _picker_slugs(api_client, h2_user)
        assert four_recipes["r_almond"].slug not in h2_picker
        assert four_recipes["r_peanut"].slug in h2_picker

        h1_picker = _picker_slugs(api_client, unique_user)
        assert four_recipes["r_almond"].slug in h1_picker
        assert four_recipes["r_peanut"].slug not in h1_picker

        # household 1 lifts its ban; the very next request offers the forbidden recipes again,
        # proving no stale cached recommendation survives a list change
        _set_exclusions(api_client, unique_user, [])
        h1_picker = _picker_slugs(api_client, unique_user)
        assert four_recipes["r_peanut"].slug in h1_picker
        assert four_recipes["r_nested"].slug in h1_picker
    finally:
        _set_exclusions(api_client, unique_user, [])
        _set_exclusions(api_client, h2_user, [])


def test_other_households_recipe_is_filtered_for_cross_household_picker(
    api_client: TestClient, unique_user: TestUser, h2_user: TestUser, foods
):
    # a recipe living in household 2 that uses household 1's banned food
    foreign_recipe = _recipe_with_food(h2_user, random_string(), foods["peanut"])
    try:
        _set_exclusions(api_client, unique_user, [foods["peanut"].id])

        slugs = _picker_slugs(api_client, unique_user)
        assert foreign_recipe.slug not in slugs

        response = _random_meal(api_client, unique_user)
        # the only recipe in the group may well be the foreign one; either it is excluded
        # (404) or another safe recipe wins -- never the foreign recipe
        if response.status_code == 200:
            assert response.json()["recipe"]["slug"] != foreign_recipe.slug
    finally:
        _set_exclusions(api_client, unique_user, [])
        try:
            h2_user.repos.recipes.delete(foreign_recipe.slug)
        except Exception:
            pass


def test_foreign_group_food_is_rejected(api_client: TestClient, unique_user: TestUser, g2_user: TestUser):
    foreign_food = g2_user.repos.ingredient_foods.create(
        IngredientFoodSave(name=random_string(), group_id=UUID(g2_user.group_id))
    )
    try:
        response = api_client.post(EXCLUSIONS, json={"foodIds": [str(foreign_food.id)]}, headers=unique_user.token)
        assert response.status_code == 201
        # the foreign-group id is silently dropped, so nothing gets excluded
        assert response.json()["excludedFoods"] == []
    finally:
        _set_exclusions(api_client, unique_user, [])


def test_mutations_require_household_manage_permission(
    api_client: TestClient, unprivileged_user: TestUser, unique_user: TestUser, foods
):
    payload = {"foodIds": [str(foods["peanut"].id)]}

    # reads stay open to any member
    response = api_client.get(EXCLUSIONS, headers=unprivileged_user.token)
    assert response.status_code == 200

    response = api_client.post(EXCLUSIONS, json=payload, headers=unprivileged_user.token)
    assert response.status_code == 403

    response = api_client.put(EXCLUSIONS, json=payload, headers=unprivileged_user.token)
    assert response.status_code == 403

    response = api_client.delete(f"{EXCLUSIONS}/{foods['peanut'].id}", headers=unprivileged_user.token)
    assert response.status_code == 403

    # nothing was written by the forbidden calls
    response = api_client.get(EXCLUSIONS, headers=unique_user.token)
    assert response.json()["excludedFoods"] == []
