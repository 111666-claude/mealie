from datetime import UTC, datetime

from mealie.db.models.household.shopping_list import ShoppingListCleanupBatchStatus
from mealie.schema.household.group_shopping_list import (
    ShoppingListCleanupSource,
    ShoppingListItemCreate,
    ShoppingListItemOut,
    ShoppingListSave,
)
from mealie.schema.response.pagination import PaginationQuery
from mealie.services.household_services.shopping_list_cleanup import ShoppingListCleanupService
from mealie.services.household_services.shopping_lists import ShoppingListService
from mealie.services.scheduler.tasks.delete_old_checked_shopping_list_items import (
    MAX_CHECKED_ITEMS,
    delete_old_checked_list_items,
)
from tests.utils.factories import random_int, random_string
from tests.utils.fixture_schemas import TestUser


def test_cleanup(unique_user: TestUser):
    database = unique_user.repos
    list_repo = database.group_shopping_lists
    list_item_repo = database.group_shopping_list_item

    shopping_list = list_repo.create(
        ShoppingListSave(
            name=random_string(),
            group_id=unique_user.group_id,
            user_id=unique_user.user_id,
        )
    )
    unchecked_items = list_item_repo.create_many(
        [
            ShoppingListItemCreate(note=random_string(), shopping_list_id=shopping_list.id)
            for _ in range(random_int(MAX_CHECKED_ITEMS + 10, MAX_CHECKED_ITEMS + 20))
        ]
    )

    # create them one at a time so the update timestamps are different
    checked_items: list[ShoppingListItemOut] = []
    for _ in range(random_int(MAX_CHECKED_ITEMS + 10, MAX_CHECKED_ITEMS + 20)):
        new_item = list_item_repo.create(
            ShoppingListItemCreate(note=random_string(), shopping_list_id=shopping_list.id)
        )
        new_item.checked = True
        checked_items.append(list_item_repo.update(new_item.id, new_item))

    # make sure we see all items
    shopping_list = list_repo.get_one(shopping_list.id)  # type: ignore
    assert shopping_list
    assert len(shopping_list.list_items) == len(unchecked_items) + len(checked_items)
    for item in unchecked_items + checked_items:
        assert item in shopping_list.list_items

    checked_items.sort(key=lambda x: x.updated_at or datetime.now(UTC), reverse=True)
    expected_kept_items = unchecked_items + checked_items[:MAX_CHECKED_ITEMS]
    expected_deleted_items = checked_items[MAX_CHECKED_ITEMS:]

    # make sure we only see the expected items
    delete_old_checked_list_items()
    database.session.commit()
    shopping_list = list_repo.get_one(shopping_list.id)  # type: ignore
    assert shopping_list
    assert len(shopping_list.list_items) == len(expected_kept_items)
    for item in expected_kept_items:
        assert item in shopping_list.list_items
    for item in expected_deleted_items:
        assert item not in shopping_list.list_items


def test_no_cleanup(unique_user: TestUser):
    database = unique_user.repos
    list_repo = database.group_shopping_lists
    list_item_repo = database.group_shopping_list_item

    shopping_list = list_repo.create(
        ShoppingListSave(
            name=random_string(),
            group_id=unique_user.group_id,
            user_id=unique_user.user_id,
        )
    )
    unchecked_items = list_item_repo.create_many(
        [
            ShoppingListItemCreate(note=random_string(), shopping_list_id=shopping_list.id)
            for _ in range(MAX_CHECKED_ITEMS)
        ]
    )

    # create them one at a time so the update timestamps are different
    checked_items: list[ShoppingListItemOut] = []
    for _ in range(MAX_CHECKED_ITEMS):
        new_item = list_item_repo.create(
            ShoppingListItemCreate(note=random_string(), shopping_list_id=shopping_list.id)
        )
        new_item.checked = True
        checked_items.append(list_item_repo.update(new_item.id, new_item))

    # make sure we see all items
    shopping_list = list_repo.get_one(shopping_list.id)  # type: ignore
    assert shopping_list
    assert len(shopping_list.list_items) == len(unchecked_items) + len(checked_items)
    for item in unchecked_items + checked_items:
        assert item in shopping_list.list_items

    # make sure we still see all items
    delete_old_checked_list_items()
    database.session.commit()
    shopping_list = list_repo.get_one(shopping_list.id)  # type: ignore
    assert shopping_list
    assert len(shopping_list.list_items) == len(unchecked_items) + len(checked_items)
    for item in unchecked_items + checked_items:
        assert item in shopping_list.list_items


def test_scheduled_cleanup_archives_into_restoreable_batch(unique_user: TestUser):
    database = unique_user.repos
    list_repo = database.group_shopping_lists
    list_item_repo = database.group_shopping_list_item

    shopping_list = list_repo.create(
        ShoppingListSave(
            name=random_string(),
            group_id=unique_user.group_id,
            user_id=unique_user.user_id,
        )
    )

    checked_items: list[ShoppingListItemOut] = []
    for _ in range(MAX_CHECKED_ITEMS + 5):
        new_item = list_item_repo.create(
            ShoppingListItemCreate(note=random_string(), shopping_list_id=shopping_list.id)
        )
        new_item.checked = True
        checked_items.append(list_item_repo.update(new_item.id, new_item))

    checked_items.sort(key=lambda x: x.updated_at or datetime.now(UTC), reverse=True)
    archived = checked_items[MAX_CHECKED_ITEMS:]

    delete_old_checked_list_items()
    database.session.commit()

    # the scheduled trim produced a pending, scheduled-source batch holding every removed item
    cleanup_service = ShoppingListService(database).cleanup_service
    page = cleanup_service.list_batches(PaginationQuery(page=1, per_page=-1))
    batches = [batch for batch in page.items if batch.shopping_list_id == shopping_list.id]
    assert len(batches) == 1
    batch = batches[0]
    assert batch.status == ShoppingListCleanupBatchStatus.pending
    assert batch.source == ShoppingListCleanupSource.scheduled.value
    assert batch.item_count == len(archived)

    # the same restore state machine used by manual cleanups brings the items back
    result = ShoppingListCleanupService(database).restore_batch(batch.id)
    assert len(result.restored_items) == len(archived)
    assert result.skipped_items == []

    refreshed = list_repo.get_one(shopping_list.id)  # type: ignore
    assert refreshed is not None
    restored_ids = {item.id for item in refreshed.list_items}
    assert {item.id for item in archived}.issubset(restored_ids)
