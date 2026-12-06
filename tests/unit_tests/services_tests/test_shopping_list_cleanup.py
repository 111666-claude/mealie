"""
Tests for the shopping list cleanup undo window.

Covers the state rules shared by manual and scheduled cleanups:
- archived batches stay pending inside the undo window and can be restored
- a restore never overwrites a same-named item created or re-edited in the meantime
- repeated restores are idempotent
- after the window elapses the purge task physically deletes the archived rows
- batches are household-scoped and invisible to other households
"""

from datetime import UTC, datetime, timedelta

import pytest
from freezegun import freeze_time

from mealie.db.models.household.shopping_list import (
    ArchivedShoppingListItem,
    ArchivedShoppingListItemStatus,
    ShoppingListCleanupBatch,
    ShoppingListCleanupBatchStatus,
    ShoppingListItem,
)
from mealie.schema.household.group_shopping_list import (
    ShoppingListCleanupSource,
    ShoppingListItemCreate,
    ShoppingListSave,
)
from mealie.services.household_services.shopping_list_cleanup import ShoppingListCleanupService
from mealie.services.household_services.shopping_lists import ShoppingListService
from tests.utils.factories import random_string
from tests.utils.fixture_schemas import TestUser

FROZEN_NOW = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)


def _make_list(user: TestUser, name: str | None = None):
    return user.repos.group_shopping_lists.create(
        ShoppingListSave(
            name=name or random_string(),
            group_id=user.group_id,
            user_id=user.user_id,
        )
    )


def _make_item(user: TestUser, list_id, *, note: str, checked: bool = False, food_id=None):
    item = user.repos.group_shopping_list_item.create(
        ShoppingListItemCreate(
            note=note,
            shopping_list_id=list_id,
            checked=checked,
            food_id=food_id,
        )
    )
    if checked:
        item.checked = True
        item = user.repos.group_shopping_list_item.update(item.id, item)
    return item


def _cleanup_service(user: TestUser) -> ShoppingListCleanupService:
    return ShoppingListService(user.repos).cleanup_service


def _archived_rows(session, batch_id) -> list[ArchivedShoppingListItem]:
    return list(session.query(ArchivedShoppingListItem).filter_by(batch_id=batch_id).all())


@freeze_time(FROZEN_NOW)
def test_manual_cleanup_creates_pending_batch_with_snapshot(unique_user: TestUser):
    repos = unique_user.repos
    shopping_list = _make_list(unique_user)

    keep = _make_item(unique_user, shopping_list.id, note="keep-me", checked=False)
    removed = _make_item(unique_user, shopping_list.id, note="remove-me", checked=True)

    batch = ShoppingListService(unique_user.repos).cleanup_checked_items(shopping_list.id)

    assert batch is not None
    assert batch.status == ShoppingListCleanupBatchStatus.pending
    assert batch.source == ShoppingListCleanupSource.manual.value
    assert batch.shopping_list_id == shopping_list.id
    assert batch.expires_at == FROZEN_NOW + timedelta(days=7)
    assert len(batch.archived_items) == 1

    archived = batch.archived_items[0]
    assert archived.original_item_id == removed.id
    assert archived.note == "remove-me"
    assert archived.status == ArchivedShoppingListItemStatus.archived

    # the live row is gone, the unchecked item is untouched
    refreshed_list = repos.group_shopping_lists.get_one(shopping_list.id)
    live_notes = {item.note for item in refreshed_list.list_items}
    assert live_notes == {"keep-me"}
    assert keep.id in {item.id for item in refreshed_list.list_items}


@freeze_time(FROZEN_NOW)
def test_restore_rebuilds_the_original_collection(unique_user: TestUser):
    repos = unique_user.repos
    session = repos.session
    service = _cleanup_service(unique_user)
    shopping_list = _make_list(unique_user)

    removed_items = [
        _make_item(unique_user, shopping_list.id, note=f"gone-{i}", checked=True) for i in range(3)
    ]
    batch = ShoppingListService(unique_user.repos).cleanup_checked_items(shopping_list.id)

    # nothing lives on the list anymore
    assert repos.group_shopping_lists.get_one(shopping_list.id).list_items == []

    result = service.restore_batch(batch.id)

    assert result.batch.status == ShoppingListCleanupBatchStatus.restored
    assert {item.original_item_id for item in result.restored_items} == {item.id for item in removed_items}
    assert result.skipped_items == []

    restored_list = repos.group_shopping_lists.get_one(shopping_list.id)
    assert {item.id for item in restored_list.list_items} == {item.id for item in removed_items}
    # items come back with their original data, including their checked state
    by_note = {item.note: item for item in restored_list.list_items}
    assert set(by_note) == {"gone-0", "gone-1", "gone-2"}
    assert all(item.checked is True for item in restored_list.list_items)

    # the batch keeps its archived audit rows, now marked restored
    statuses = {row.status for row in _archived_rows(session, batch.id)}
    assert statuses == {ArchivedShoppingListItemStatus.restored}


@freeze_time(FROZEN_NOW)
def test_restore_skips_same_named_items_created_in_the_meantime(unique_user: TestUser):
    repos = unique_user.repos
    service = _cleanup_service(unique_user)
    shopping_list = _make_list(unique_user)

    conflicting = _make_item(unique_user, shopping_list.id, note="milk", checked=True)
    other = _make_item(unique_user, shopping_list.id, note="eggs", checked=True)
    batch = ShoppingListService(unique_user.repos).cleanup_checked_items(shopping_list.id)
    assert repos.group_shopping_lists.get_one(shopping_list.id).list_items == []

    # the family re-adds "milk" while the batch is still undo-able
    new_milk = _make_item(unique_user, shopping_list.id, note="milk", checked=False)

    result = service.restore_batch(batch.id)

    restored_ids = {item.original_item_id for item in result.restored_items}
    skipped_ids = {item.original_item_id for item in result.skipped_items}
    assert restored_ids == {other.id}
    assert skipped_ids == {conflicting.id}

    final_list = repos.group_shopping_lists.get_one(shopping_list.id)
    final_ids = {item.id for item in final_list.list_items}
    # the new item is preserved (not overwritten), only eggs comes back
    assert final_ids == {new_milk.id, other.id}
    milk_row = next(item for item in final_list.list_items if item.note == "milk")
    assert milk_row.id == new_milk.id
    assert milk_row.checked is False

    # skipped rows remain in the batch instead of being silently dropped
    skipped = next(item for item in result.batch.archived_items if item.original_item_id == conflicting.id)
    assert skipped.status == ArchivedShoppingListItemStatus.skipped_conflict


@freeze_time(FROZEN_NOW)
def test_repeated_restore_is_idempotent(unique_user: TestUser):
    repos = unique_user.repos
    service = _cleanup_service(unique_user)
    shopping_list = _make_list(unique_user)

    removed = [_make_item(unique_user, shopping_list.id, note=f"n-{i}", checked=True) for i in range(2)]
    batch = ShoppingListService(unique_user.repos).cleanup_checked_items(shopping_list.id)

    first = service.restore_batch(batch.id)
    assert len(first.restored_items) == 2

    # a second restore must not duplicate the rows
    second = service.restore_batch(batch.id)
    assert second.restored_items == []
    assert second.skipped_items == []

    final_list = repos.group_shopping_lists.get_one(shopping_list.id)
    assert {item.id for item in final_list.list_items} == {item.id for item in removed}


@freeze_time(FROZEN_NOW + timedelta(days=30))
def test_restore_after_expiry_is_refused_and_purge_deletes_rows(unique_user: TestUser):
    repos = unique_user.repos
    session = repos.session
    service = _cleanup_service(unique_user)
    frozen_now = FROZEN_NOW + timedelta(days=30)
    shopping_list = _make_list(unique_user)

    _make_item(unique_user, shopping_list.id, note="old", checked=True)
    batch = ShoppingListService(unique_user.repos).cleanup_checked_items(shopping_list.id)
    batch_id = batch.id
    assert session.query(ShoppingListCleanupBatch).filter_by(id=batch_id).one().status == (
        ShoppingListCleanupBatchStatus.pending
    )

    # inside the window the batch is still restorable
    with freeze_time(frozen_now + timedelta(days=6, hours=23)):
        assert service.get_batch(batch_id).status == ShoppingListCleanupBatchStatus.pending

    # once the window elapses restore returns 404 and the purge task owns the rows
    with freeze_time(frozen_now + timedelta(days=7, minutes=1)):
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as exc_info:
            service.restore_batch(batch_id)
        assert exc_info.value.status_code == 404

        # purge every expired batch; other tests share the database and the frozen clock
        service.purge_expired_batches()

    assert session.get(ShoppingListCleanupBatch, batch_id) is None
    assert (
        session.query(ArchivedShoppingListItem).filter_by(batch_id=batch_id).count() == 0
    )
    assert session.query(ShoppingListItem).filter_by(shopping_list_id=shopping_list.id).count() == 0


@freeze_time(FROZEN_NOW + timedelta(days=60))
def test_purge_keeps_batches_still_inside_the_window(unique_user: TestUser):
    service = _cleanup_service(unique_user)
    frozen_now = FROZEN_NOW + timedelta(days=60)
    shopping_list = _make_list(unique_user)
    _make_item(unique_user, shopping_list.id, note="recent", checked=True)
    batch = ShoppingListService(unique_user.repos).cleanup_checked_items(shopping_list.id)

    with freeze_time(frozen_now + timedelta(days=3)):
        assert service.purge_expired_batches() == 0

    assert service.get_batch(batch.id).status == ShoppingListCleanupBatchStatus.pending


@freeze_time(FROZEN_NOW)
def test_batches_are_household_scoped(unique_user: TestUser, g2_user: TestUser):
    shopping_list = _make_list(unique_user)
    _make_item(unique_user, shopping_list.id, note="private", checked=True)
    batch = ShoppingListService(unique_user.repos).cleanup_checked_items(shopping_list.id)

    # the other group/household's scoped repos cannot see or restore the batch
    other_service = _cleanup_service(g2_user)
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc_info:
        other_service.get_batch(batch.id)
    assert exc_info.value.status_code == 404

    with pytest.raises(HTTPException) as exc_info:
        other_service.restore_batch(batch.id)
    assert exc_info.value.status_code == 404

    # and it doesn't show up in their listing either
    from mealie.schema.response.pagination import PaginationQuery

    page = other_service.list_batches(PaginationQuery(page=1, per_page=-1))
    assert all(item.id != batch.id for item in page.items)

    # the owner can still reach it
    assert _cleanup_service(unique_user).get_batch(batch.id).id == batch.id


@freeze_time(FROZEN_NOW)
def test_restore_after_original_list_deleted_skips_items_and_keeps_batch(unique_user: TestUser):
    repos = unique_user.repos
    service = _cleanup_service(unique_user)
    shopping_list = _make_list(unique_user)
    removed = _make_item(unique_user, shopping_list.id, note="doomed-list-item", checked=True)

    batch = ShoppingListService(unique_user.repos).cleanup_checked_items(shopping_list.id)

    # the family deletes the shopping list itself while the batch is still inside the undo window
    repos.group_shopping_lists.delete(shopping_list.id)
    assert repos.group_shopping_lists.get_one(shopping_list.id) is None

    # the batch survives and is still visible to the household
    stored = service.get_batch(batch.id)
    assert stored.shopping_list_id is None
    assert stored.shopping_list_name == shopping_list.name

    # restore cannot target a missing list, so every archived row is skipped instead of erroring
    result = service.restore_batch(batch.id)
    assert result.restored_items == []
    assert {item.original_item_id for item in result.skipped_items} == {removed.id}
    assert all(
        item.status == ArchivedShoppingListItemStatus.skipped_conflict
        for item in result.batch.archived_items
    )


@freeze_time(FROZEN_NOW)
def test_restore_skips_same_named_item_re_edited_in_the_meantime(unique_user: TestUser):
    repos = unique_user.repos
    service = _cleanup_service(unique_user)
    shopping_list = _make_list(unique_user)

    original = _make_item(unique_user, shopping_list.id, note="flour", checked=True)
    batch = ShoppingListService(unique_user.repos).cleanup_checked_items(shopping_list.id)

    # the family re-creates the same entry and edits its quantity before the undo runs
    replacement = _make_item(unique_user, shopping_list.id, note="flour", checked=False)
    replacement.quantity = 42
    replacement = repos.group_shopping_list_item.update(replacement.id, replacement)

    result = service.restore_batch(batch.id)
    assert {item.original_item_id for item in result.skipped_items} == {original.id}
    assert result.restored_items == []

    final_list = repos.group_shopping_lists.get_one(shopping_list.id)
    assert len(final_list.list_items) == 1
    surviving = final_list.list_items[0]
    # the re-edited row keeps both its identity and its edited quantity
    assert surviving.id == replacement.id
    assert surviving.quantity == 42
