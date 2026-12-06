import pytest
from fastapi.testclient import TestClient
from pydantic import UUID4

from mealie.schema.household.group_shopping_list import (
    ShoppingListItemCreate,
    ShoppingListItemOut,
    ShoppingListOut,
    ShoppingListSave,
)
from mealie.schema.recipe.recipe_ingredient import IngredientFoodSave, IngredientUnitSave
from tests import utils
from tests.utils import api_routes
from tests.utils.factories import random_string
from tests.utils.fixture_schemas import TestUser

# A fixed three-line receipt, as recorded from the OCR/model output.
# Line 2 ("APPLES 1 KG") deliberately matches two same-name list items with different units.
RECEIPT_LINES = [
    {"rawText": "MILK 2L", "foodName": "Milk", "quantity": 2, "unitText": "L"},
    {"rawText": "APPLES 1 KG", "foodName": "Apple", "quantity": 1, "unitText": "kg"},
    {"rawText": "BREAD 1", "foodName": "Bread", "quantity": 1, "unitText": None},
]


@pytest.fixture(scope="module")
def receipt_units(unique_user: TestUser) -> dict[str, UUID4]:
    database = unique_user.repos
    units = {}
    for name, abbreviation, standard_unit in [
        ("liter", "L", "liter"),
        ("kilogram", "kg", "kilogram"),
        ("gram", "g", "gram"),
    ]:
        unit = database.ingredient_units.create(
            IngredientUnitSave(
                name=name,
                abbreviation=abbreviation,
                standard_quantity=1,
                standard_unit=standard_unit,
                group_id=unique_user.group_id,
            )
        )
        units[name] = unit.id

    return units


@pytest.fixture(scope="module")
def receipt_foods(unique_user: TestUser) -> dict[str, UUID4]:
    database = unique_user.repos
    foods = {}
    for name in ["Milk", "Apple"]:
        food = database.ingredient_foods.create(IngredientFoodSave(name=name, group_id=unique_user.group_id))
        foods[name] = food.id

    return foods


@pytest.fixture(scope="function")
def receipt_list(unique_user: TestUser, receipt_units, receipt_foods) -> dict[str, ShoppingListItemOut]:
    """A fresh shopping list per test: milk plus two same-name apple items with different units"""

    database = unique_user.repos
    shopping_list = database.group_shopping_lists.create(
        ShoppingListSave(
            name=random_string(10),
            group_id=unique_user.group_id,
            user_id=unique_user.user_id,
        )
    )

    items = {}
    for key, food_id, quantity, unit_id in [
        ("milk", receipt_foods["Milk"], 2, receipt_units["liter"]),
        ("apple_grams", receipt_foods["Apple"], 500, receipt_units["gram"]),
        ("apple_kg", receipt_foods["Apple"], 1, receipt_units["kilogram"]),
    ]:
        item = database.group_shopping_list_item.create(
            ShoppingListItemCreate(
                shopping_list_id=shopping_list.id,
                quantity=quantity,
                food_id=food_id,
                unit_id=unit_id,
            )
        )
        items[key] = item

    items["list"] = shopping_list
    yield items

    try:
        database.group_shopping_lists.delete(shopping_list.id)
    except Exception:  # Entry Deleted in Test
        pass


def match_receipt(api_client: TestClient, user: TestUser, list_id: UUID4) -> dict:
    response = api_client.post(
        api_routes.households_shopping_lists_item_id_receipt_match(list_id),
        json={"lines": RECEIPT_LINES},
        headers=user.token,
    )
    return utils.assert_deserialize(response, 200)


def confirm_receipt(api_client: TestClient, user: TestUser, list_id: UUID4, payload: dict) -> dict:
    response = api_client.post(
        api_routes.households_shopping_lists_item_id_receipt_confirm(list_id),
        json=payload,
        headers=user.token,
    )
    return utils.assert_deserialize(response, 200)


def get_checked_state(api_client: TestClient, user: TestUser, list_id: UUID4) -> dict[str, bool]:
    response = api_client.get(
        api_routes.households_shopping_lists_item_id(list_id),
        headers=user.token,
    )
    as_json = utils.assert_deserialize(response, 200)
    return {item["id"]: item["checked"] for item in as_json["listItems"]}


def test_receipt_match_is_explainable_and_read_only(
    api_client: TestClient, unique_user: TestUser, receipt_list: dict
) -> None:
    shopping_list: ShoppingListOut = receipt_list["list"]

    match = match_receipt(api_client, unique_user, shopping_list.id)
    assert match["shoppingListId"] == str(shopping_list.id)
    assert match["receiptId"]

    # the same receipt always derives the same id
    rematch = match_receipt(api_client, unique_user, shopping_list.id)
    assert rematch["receiptId"] == match["receiptId"]

    lines = match["lines"]
    assert len(lines) == 3

    # line 1: milk matches exactly one item, same unit, nothing uncertain
    milk_line = lines[0]
    assert milk_line["sourceLine"]["rawText"] == "MILK 2L"
    assert len(milk_line["candidates"]) == 1
    milk_candidate = milk_line["candidates"][0]
    assert milk_candidate["listItem"]["id"] == str(receipt_list["milk"].id)
    assert milk_candidate["unitStatus"] == "same_unit"
    assert milk_candidate["unitConversion"] is None
    assert milk_candidate["uncertainties"] == []
    assert milk_line["uncertainties"] == []

    # line 2: the same-name apple items are both candidates, told apart by their units
    apple_line = lines[1]
    assert apple_line["sourceLine"]["rawText"] == "APPLES 1 KG"
    assert "multiple-candidates" in apple_line["uncertainties"]
    candidates_by_item_id = {candidate["listItem"]["id"]: candidate for candidate in apple_line["candidates"]}
    assert set(candidates_by_item_id) == {str(receipt_list["apple_grams"].id), str(receipt_list["apple_kg"].id)}

    kg_candidate = candidates_by_item_id[str(receipt_list["apple_kg"].id)]
    assert kg_candidate["unitStatus"] == "same_unit"

    gram_candidate = candidates_by_item_id[str(receipt_list["apple_grams"].id)]
    assert gram_candidate["unitStatus"] == "converted"
    conversion = gram_candidate["unitConversion"]
    assert conversion["fromUnit"] == "kilogram"
    assert conversion["toUnit"] == "gram"
    assert conversion["fromQuantity"] == 1
    assert conversion["toQuantity"] == 1000

    # line 3: bread is not on the list
    bread_line = lines[2]
    assert bread_line["candidates"] == []
    assert "no-matching-item" in bread_line["uncertainties"]

    # matching is a preview: nothing on the list may change before confirmation
    checked_state = get_checked_state(api_client, unique_user, shopping_list.id)
    assert checked_state == {
        str(receipt_list["milk"].id): False,
        str(receipt_list["apple_grams"].id): False,
        str(receipt_list["apple_kg"].id): False,
    }


def test_receipt_confirm_checks_off_and_is_idempotent(
    api_client: TestClient, unique_user: TestUser, receipt_list: dict
) -> None:
    shopping_list: ShoppingListOut = receipt_list["list"]
    match = match_receipt(api_client, unique_user, shopping_list.id)

    confirm_payload = {
        "receiptId": match["receiptId"],
        "matches": [
            {"lineIndex": 0, "listItemId": str(receipt_list["milk"].id)},
            {"lineIndex": 1, "listItemId": str(receipt_list["apple_kg"].id)},
            # a duplicated decision (e.g. a retried form submit) must not double-apply
            {"lineIndex": 0, "listItemId": str(receipt_list["milk"].id)},
        ],
    }

    confirmed = confirm_receipt(api_client, unique_user, shopping_list.id, confirm_payload)
    assert confirmed["alreadyProcessed"] is False
    assert {item["id"] for item in confirmed["checkedItems"]} == {
        str(receipt_list["milk"].id),
        str(receipt_list["apple_kg"].id),
    }
    assert confirmed["skippedItems"] == []

    expected_state = {
        str(receipt_list["milk"].id): True,
        str(receipt_list["apple_grams"].id): False,
        str(receipt_list["apple_kg"].id): True,
    }
    assert get_checked_state(api_client, unique_user, shopping_list.id) == expected_state

    # retrying the same confirmation changes nothing
    retried = confirm_receipt(api_client, unique_user, shopping_list.id, confirm_payload)
    assert retried["alreadyProcessed"] is True
    assert {item["id"] for item in retried["checkedItems"]} == {
        str(receipt_list["milk"].id),
        str(receipt_list["apple_kg"].id),
    }
    assert get_checked_state(api_client, unique_user, shopping_list.id) == expected_state

    # scanning the same receipt again derives the same id, so it cannot be applied twice
    rematch = match_receipt(api_client, unique_user, shopping_list.id)
    assert rematch["receiptId"] == match["receiptId"]
    reconfirmed = confirm_receipt(
        api_client,
        unique_user,
        shopping_list.id,
        {"receiptId": rematch["receiptId"], "matches": confirm_payload["matches"]},
    )
    assert reconfirmed["alreadyProcessed"] is True
    assert get_checked_state(api_client, unique_user, shopping_list.id) == expected_state


def test_receipt_confirm_rejects_items_from_other_lists(
    api_client: TestClient, unique_user: TestUser, receipt_list: dict, shopping_list: ShoppingListOut
) -> None:
    own_list: ShoppingListOut = receipt_list["list"]
    match = match_receipt(api_client, unique_user, own_list.id)

    # an item from another list of the same household is not a valid confirmation target
    other_item = {
        "shopping_list_id": str(shopping_list.id),
        "note": random_string(10),
        "quantity": 1,
    }
    response = api_client.post(api_routes.households_shopping_items, json=other_item, headers=unique_user.token)
    other_item_id = utils.assert_deserialize(response, 201)["createdItems"][0]["id"]

    response = api_client.post(
        api_routes.households_shopping_lists_item_id_receipt_confirm(own_list.id),
        json={"receiptId": match["receiptId"], "matches": [{"lineIndex": 0, "listItemId": other_item_id}]},
        headers=unique_user.token,
    )
    assert response.status_code == 404

    # the failed confirmation must not have consumed the receipt id
    confirmed = confirm_receipt(
        api_client,
        unique_user,
        own_list.id,
        {"receiptId": match["receiptId"], "matches": [{"lineIndex": 0, "listItemId": str(receipt_list["milk"].id)}]},
    )
    assert confirmed["alreadyProcessed"] is False


def test_receipt_endpoints_are_household_scoped(
    api_client: TestClient, unique_user: TestUser, h2_user: TestUser, receipt_list: dict
) -> None:
    own_list: ShoppingListOut = receipt_list["list"]

    # a list owned by another household cannot be matched or confirmed against
    h2_list = h2_user.repos.group_shopping_lists.create(
        ShoppingListSave(name=random_string(10), group_id=h2_user.group_id, user_id=h2_user.user_id)
    )
    h2_item = h2_user.repos.group_shopping_list_item.create(
        ShoppingListItemCreate(shopping_list_id=h2_list.id, note="Milk", quantity=1)
    )

    for user, list_id in [(unique_user, h2_list.id), (h2_user, own_list.id)]:
        response = api_client.post(
            api_routes.households_shopping_lists_item_id_receipt_match(list_id),
            json={"lines": RECEIPT_LINES},
            headers=user.token,
        )
        assert response.status_code == 404

        response = api_client.post(
            api_routes.households_shopping_lists_item_id_receipt_confirm(list_id),
            json={"receiptId": "some-receipt", "matches": []},
            headers=user.token,
        )
        assert response.status_code == 404

    # an item from another household's list is not a valid confirmation target either
    match = match_receipt(api_client, unique_user, own_list.id)
    response = api_client.post(
        api_routes.households_shopping_lists_item_id_receipt_confirm(own_list.id),
        json={"receiptId": match["receiptId"], "matches": [{"lineIndex": 0, "listItemId": str(h2_item.id)}]},
        headers=unique_user.token,
    )
    assert response.status_code == 404

    h2_user.repos.group_shopping_lists.delete(h2_list.id)
