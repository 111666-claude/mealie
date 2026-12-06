"""
API tests for the shopping list cleanup undo window.

Exercises the full HTTP surface: manual cleanup, batch listing/detail, restore (including
same-name conflicts and idempotency), expiry via the scheduled purge task, and cross-household
isolation.
"""

from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient
from freezegun import freeze_time

from mealie.schema.household.group_shopping_list import ShoppingListItemCreate, ShoppingListSave
from mealie.services.scheduler.tasks.delete_old_checked_shopping_list_items import (
    purge_expired_shopping_list_cleanup_batches,
)
from tests import utils
from tests.utils import api_routes
from tests.utils.factories import random_string
from tests.utils.fixture_schemas import TestUser

FROZEN_NOW = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)


def _create_list(user: TestUser):
    return user.repos.group_shopping_lists.create(
        ShoppingListSave(name=random_string(), group_id=user.group_id, user_id=user.user_id)
    )


def _create_item(user: TestUser, list_id, *, note: str, checked: bool):
    item = user.repos.group_shopping_list_item.create(
        ShoppingListItemCreate(note=note, shopping_list_id=list_id, checked=False)
    )
    if checked:
        item.checked = True
        item = user.repos.group_shopping_list_item.update(item.id, item)
    return item


@freeze_time(FROZEN_NOW)
def test_cleanup_and_restore_flow(api_client: TestClient, unique_user: TestUser):
    shopping_list = _create_list(unique_user)
    removed = [
        _create_item(unique_user, shopping_list.id, note=f"api-{i}", checked=True) for i in range(3)
    ]
    _create_item(unique_user, shopping_list.id, note="staying", checked=False)

    # manual cleanup through the API archives the checked items
    response = api_client.post(
        api_routes.households_shopping_lists_item_id_cleanup(shopping_list.id),
        headers=unique_user.token,
    )
    batch = utils.assert_deserialize(response, 200)
    assert batch["source"] == "manual"
    assert batch["status"] == "pending"
    assert batch["itemCount"] == 3
    assert batch["expiresAt"] is not None
    batch_id = batch["id"]

    live = api_client.get(
        api_routes.households_shopping_lists_item_id(shopping_list.id), headers=unique_user.token
    )
    live_notes = {item["note"] for item in live.json()["listItems"]}
    assert live_notes == {"staying"}

    # the batch shows up in the household's listing and detail endpoints
    listing = api_client.get(api_routes.households_shopping_cleanup_batches, headers=unique_user.token)
    listed = utils.assert_deserialize(listing, 200)
    assert any(item["id"] == batch_id for item in listed["items"])

    detail = api_client.get(
        api_routes.households_shopping_cleanup_batches_batch_id(batch_id), headers=unique_user.token
    )
    detail_json = utils.assert_deserialize(detail, 200)
    assert {item["originalItemId"] for item in detail_json["archivedItems"]} == {
        str(item.id) for item in removed
    }

    # restore brings every item back with its original id
    restore = api_client.post(
        api_routes.households_shopping_cleanup_batches_batch_id_restore(batch_id),
        headers=unique_user.token,
    )
    restore_json = utils.assert_deserialize(restore, 200)
    assert restore_json["batch"]["status"] == "restored"
    assert len(restore_json["restoredItems"]) == 3
    assert restore_json["skippedItems"] == []

    live = api_client.get(
        api_routes.households_shopping_lists_item_id(shopping_list.id), headers=unique_user.token
    )
    live_items = live.json()["listItems"]
    assert {item["id"] for item in live_items} == {str(item.id) for item in removed} | {
        next(item["id"] for item in live_items if item["note"] == "staying")
    }
    assert {item["note"] for item in live_items} == {
        "api-0",
        "api-1",
        "api-2",
        "staying",
    }


@freeze_time(FROZEN_NOW)
def test_restore_does_not_overwrite_same_named_item(api_client: TestClient, unique_user: TestUser):
    shopping_list = _create_list(unique_user)
    original = _create_item(unique_user, shopping_list.id, note="butter", checked=True)
    batch = api_client.post(
        api_routes.households_shopping_lists_item_id_cleanup(shopping_list.id),
        headers=unique_user.token,
    ).json()

    # re-add the same entry while the batch is still inside the undo window
    new_item = _create_item(unique_user, shopping_list.id, note="butter", checked=False)

    restore = api_client.post(
        api_routes.households_shopping_cleanup_batches_batch_id_restore(batch["id"]),
        headers=unique_user.token,
    )
    restore_json = utils.assert_deserialize(restore, 200)
    assert len(restore_json["restoredItems"]) == 0
    assert len(restore_json["skippedItems"]) == 1
    assert restore_json["skippedItems"][0]["originalItemId"] == str(original.id)
    assert restore_json["skippedItems"][0]["status"] == "skipped_conflict"

    # the new item is preserved, the archived one never came back
    live = api_client.get(
        api_routes.households_shopping_lists_item_id(shopping_list.id), headers=unique_user.token
    )
    live_items = live.json()["listItems"]
    assert len(live_items) == 1
    assert live_items[0]["id"] == str(new_item.id)


@freeze_time(FROZEN_NOW)
def test_repeated_restore_is_idempotent(api_client: TestClient, unique_user: TestUser):
    shopping_list = _create_list(unique_user)
    _create_item(unique_user, shopping_list.id, note="once", checked=True)
    batch = api_client.post(
        api_routes.households_shopping_lists_item_id_cleanup(shopping_list.id),
        headers=unique_user.token,
    ).json()

    first = api_client.post(
        api_routes.households_shopping_cleanup_batches_batch_id_restore(batch["id"]),
        headers=unique_user.token,
    )
    assert len(first.json()["restoredItems"]) == 1

    second = api_client.post(
        api_routes.households_shopping_cleanup_batches_batch_id_restore(batch["id"]),
        headers=unique_user.token,
    )
    second_json = utils.assert_deserialize(second, 200)
    assert second_json["restoredItems"] == []
    assert second_json["skippedItems"] == []

    live = api_client.get(
        api_routes.households_shopping_lists_item_id(shopping_list.id), headers=unique_user.token
    )
    assert len(live.json()["listItems"]) == 1


@freeze_time(FROZEN_NOW)
def test_cleanup_with_no_checked_items_returns_empty(api_client: TestClient, unique_user: TestUser):
    shopping_list = _create_list(unique_user)
    _create_item(unique_user, shopping_list.id, note="unchecked", checked=False)

    before = {
        item["id"]
        for item in api_client.get(
            api_routes.households_shopping_cleanup_batches, headers=unique_user.token
        ).json()["items"]
    }

    response = api_client.post(
        api_routes.households_shopping_lists_item_id_cleanup(shopping_list.id),
        headers=unique_user.token,
    )
    assert response.status_code == 200
    assert response.json() is None

    after = {
        item["id"]
        for item in api_client.get(
            api_routes.households_shopping_cleanup_batches, headers=unique_user.token
        ).json()["items"]
    }
    # no new batch was created by the empty cleanup
    assert after == before


def test_expired_batch_is_purged_and_no_longer_restorable(
    api_client: TestClient, unique_user: TestUser
):
    # freeze only around the cleanup lifecycle, so the user's auth token is minted at real time
    with freeze_time(FROZEN_NOW):
        shopping_list = _create_list(unique_user)
        _create_item(unique_user, shopping_list.id, note="expiring", checked=True)
        batch = api_client.post(
            api_routes.households_shopping_lists_item_id_cleanup(shopping_list.id),
            headers=unique_user.token,
        ).json()
        batch_id = batch["id"]

    with freeze_time(FROZEN_NOW + timedelta(days=7, minutes=1)):
        # the original token expired with the clock, so re-authenticate inside the frozen window
        fresh_token = utils.login(
            {"username": unique_user.username, "password": unique_user.password}, api_client
        )

        # restore is refused once the window closes
        restore = api_client.post(
            api_routes.households_shopping_cleanup_batches_batch_id_restore(batch_id),
            headers=fresh_token,
        )
        assert restore.status_code == 404

        # the scheduled task physically removes the expired batch
        purge_expired_shopping_list_cleanup_batches()
        unique_user.repos.session.commit()

        assert (
            api_client.get(
                api_routes.households_shopping_cleanup_batches_batch_id(batch_id),
                headers=fresh_token,
            ).status_code
            == 404
        )


@freeze_time(FROZEN_NOW)
def test_cleanup_batches_are_invisible_to_other_households(
    api_client: TestClient, unique_user: TestUser, g2_user: TestUser
):
    shopping_list = _create_list(unique_user)
    _create_item(unique_user, shopping_list.id, note="household-private", checked=True)
    batch = api_client.post(
        api_routes.households_shopping_lists_item_id_cleanup(shopping_list.id),
        headers=unique_user.token,
    ).json()
    batch_id = batch["id"]

    # another group/household cannot list, view or restore it
    listing = api_client.get(api_routes.households_shopping_cleanup_batches, headers=g2_user.token)
    assert all(item["id"] != batch_id for item in listing.json()["items"])

    assert (
        api_client.get(
            api_routes.households_shopping_cleanup_batches_batch_id(batch_id),
            headers=g2_user.token,
        ).status_code
        == 404
    )
    assert (
        api_client.post(
            api_routes.households_shopping_cleanup_batches_batch_id_restore(batch_id),
            headers=g2_user.token,
        ).status_code
        == 404
    )

    # the owner still has access
    assert (
        api_client.get(
            api_routes.households_shopping_cleanup_batches_batch_id(batch_id),
            headers=unique_user.token,
        ).status_code
        == 200
    )
