from datetime import UTC, datetime

from pydantic import UUID4
from sqlalchemy import select, update

from mealie.db.models.household.shopping_list import (
    ArchivedShoppingListItem,
    ShoppingList,
    ShoppingListCleanupBatch,
    ShoppingListCleanupBatchStatus,
)
from mealie.schema.household.group_shopping_list import (
    ArchivedShoppingListItemOut,
    ShoppingListCleanupBatchOut,
    ShoppingListCleanupBatchSummary,
    ShoppingListOut,
    ShoppingListUpdate,
)

from .repository_generic import GroupRepositoryGeneric, HouseholdRepositoryGeneric


class RepositoryShoppingList(HouseholdRepositoryGeneric[ShoppingListOut, ShoppingList]):
    def update(self, item_id: UUID4, data: ShoppingListUpdate | dict) -> ShoppingListOut:  # type: ignore[override]
        return super().update(item_id, data)

    def _detach_cleanup_archives(self, list_id: UUID4) -> None:
        """
        Null the list reference on cleanup batches and archived items before deleting the list.

        The columns carry `ON DELETE SET NULL` for databases that enforce foreign keys, but SQLite
        (used by tests and the default deployment) does not, so the detach is done explicitly here to
        keep behavior identical across backends. The batch's audit trail survives the list deletion.
        """
        self.session.execute(
            update(ShoppingListCleanupBatch)
            .where(ShoppingListCleanupBatch.shopping_list_id == list_id)
            .values(shopping_list_id=None)
        )
        self.session.execute(
            update(ArchivedShoppingListItem)
            .where(ArchivedShoppingListItem.shopping_list_id == list_id)
            .values(shopping_list_id=None)
        )

    def delete(self, value, match_key: str | None = None) -> ShoppingListOut:
        match_key = match_key or self.primary_key
        if match_key == self.primary_key:
            self._detach_cleanup_archives(value)
        return super().delete(value, match_key)

    def delete_many(self, values) -> list[ShoppingListOut]:
        for list_id in values:
            self._detach_cleanup_archives(list_id)
        return super().delete_many(values)


class RepositoryShoppingListCleanupBatches(
    HouseholdRepositoryGeneric[ShoppingListCleanupBatchOut, ShoppingListCleanupBatch]
):
    """Household-scoped access to cleanup batches; cross-household reads are blocked by the base repo."""

    def page_all(self, pagination, override=None, search=None, extra_filter=None):
        # listings don't need the nested archived item snapshots
        return super().page_all(
            pagination,
            override=override or ShoppingListCleanupBatchSummary,
            search=search,
            extra_filter=extra_filter,
        )

    def get_expired_batches(self, now: datetime | None = None) -> list[ShoppingListCleanupBatch]:
        """Pending batches whose undo window has elapsed. Unscoped: only the scheduled purge calls this."""
        now = now or datetime.now(UTC)
        stmt = (
            select(ShoppingListCleanupBatch)
            .where(ShoppingListCleanupBatch.status == ShoppingListCleanupBatchStatus.pending)
            .where(ShoppingListCleanupBatch.expires_at <= now)
        )
        return list(self.session.execute(stmt).scalars().all())


class UnscopedRepositoryShoppingListCleanupBatches(
    GroupRepositoryGeneric[ShoppingListCleanupBatchOut, ShoppingListCleanupBatch]
):
    """
    Unscoped variant used only by server-side scheduled tasks, which must purge across every
    household. Request-scoped code always goes through the household-scoped repository instead.
    """

    def get_expired_batches(self, now: datetime | None = None) -> list[ShoppingListCleanupBatch]:
        now = now or datetime.now(UTC)
        stmt = (
            select(ShoppingListCleanupBatch)
            .where(ShoppingListCleanupBatch.status == ShoppingListCleanupBatchStatus.pending)
            .where(ShoppingListCleanupBatch.expires_at <= now)
        )
        return list(self.session.execute(stmt).scalars().all())


class RepositoryArchivedShoppingListItems(
    HouseholdRepositoryGeneric[ArchivedShoppingListItemOut, ArchivedShoppingListItem]
):
    """Household-scoped access to archived shopping list items."""
