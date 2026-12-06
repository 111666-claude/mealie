"""
Shopping list cleanup with an undo window.

Both the manual "clear checked items" action and the daily scheduled cleanup go through
`ShoppingListCleanupService.archive_items`. Items are never hard-deleted there: they are copied
into a `ShoppingListCleanupBatch` (with their recipe references and extras) and the original rows
are deleted. A batch stays `pending` for `SHOPPING_LIST_CLEANUP_UNDO_DAYS`, during which the
household can restore it. A restore never overwrites a same-named item that was created or edited
in the meantime; those archived rows are marked `skipped_conflict` and stay behind. Once the window
elapses, `purge_expired_batches` physically deletes the batch and everything it still holds.
"""

from datetime import UTC, datetime, timedelta

from pydantic import UUID4
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from mealie.core.config import get_app_settings
from mealie.db.models.household.shopping_list import (
    ArchivedShoppingListItem,
    ArchivedShoppingListItemExtras,
    ArchivedShoppingListItemRecipeReference,
    ArchivedShoppingListItemStatus,
    ShoppingList,
    ShoppingListCleanupBatch,
    ShoppingListCleanupBatchStatus,
    ShoppingListItem,
    ShoppingListItemRecipeReference,
)
from mealie.db.models.recipe.api_extras import ShoppingListItemExtras
from mealie.routes._base.permissions import not_found
from mealie.schema.household.group_shopping_list import (
    ArchivedShoppingListItemOut,
    ShoppingListCleanupBatchOut,
    ShoppingListCleanupBatchRestoreOut,
    ShoppingListCleanupSource,
)
from mealie.schema.response.pagination import PaginationBase, PaginationQuery


class ShoppingListCleanupService:
    def __init__(self, repos) -> None:
        self.repos = repos
        self.session: Session = repos.session

    # ------------------------------------------------------------------
    # Archive
    # ------------------------------------------------------------------

    def _undo_deadline(self, now: datetime) -> datetime:
        undo_days = get_app_settings().SHOPPING_LIST_CLEANUP_UNDO_DAYS
        return now + timedelta(days=undo_days)

    def archive_items(
        self,
        items: list[ShoppingListItem],
        *,
        source: ShoppingListCleanupSource,
        now: datetime | None = None,
    ) -> ShoppingListCleanupBatch | None:
        """
        Move the given items off their list into a new cleanup batch.

        The items' full state (including the original id, recipe references and extras) is snapshotted
        before the live rows are deleted. Manual and scheduled cleanups share this entry point, so the
        state rules are identical for both.
        """
        if not items:
            return None

        now = now or datetime.now(UTC)
        first = items[0]
        shopping_list = first.shopping_list
        batch = ShoppingListCleanupBatch(
            session=self.session,
            group_id=first.group_id,
            household_id=first.household_id,
            shopping_list_id=shopping_list.id if shopping_list else first.shopping_list_id,
            shopping_list_name=shopping_list.name if shopping_list else None,
            source=source.value,
            status=ShoppingListCleanupBatchStatus.pending,
            expires_at=self._undo_deadline(now),
        )
        self.session.add(batch)
        # populate batch.id without ending the transaction
        self.session.flush()

        touched_list_ids: set[UUID4] = set()
        for item in items:
            archived = ArchivedShoppingListItem(
                session=self.session,
                batch_id=batch.id,
                group_id=item.group_id,
                household_id=item.household_id,
                original_item_id=item.id,
                shopping_list_id=item.shopping_list_id,
                is_ingredient=item.is_ingredient,
                position=item.position,
                checked=item.checked,
                quantity=item.quantity,
                note=item.note,
                is_food=item.is_food,
                unit_id=item.unit_id,
                food_id=item.food_id,
                label_id=item.label_id,
                status=ArchivedShoppingListItemStatus.archived,
            )
            self.session.add(archived)
            self.session.flush()

            for extra in item.extras:
                self.session.add(
                    ArchivedShoppingListItemExtras(
                        session=self.session,
                        archived_item_id=archived.id,
                        key_name=extra.key_name,
                        value=extra.value,
                    )
                )

            for ref in item.recipe_references:
                self.session.add(
                    ArchivedShoppingListItemRecipeReference(
                        session=self.session,
                        archived_item_id=archived.id,
                        recipe_id=ref.recipe_id,
                        recipe_quantity=ref.recipe_quantity,
                        recipe_scale=ref.recipe_scale,
                        recipe_note=ref.recipe_note,
                    )
                )

            if item.shopping_list_id:
                touched_list_ids.add(item.shopping_list_id)

            # delete the live row; its recipe references and extras cascade away
            self.session.delete(item)

        for list_id in touched_list_ids:
            shopping_list = self.session.get(ShoppingList, list_id)
            if shopping_list is not None:
                shopping_list.updated_at = now

        self.session.commit()
        self.session.refresh(batch)
        return batch

    # ------------------------------------------------------------------
    # Restore
    # ------------------------------------------------------------------

    @staticmethod
    def _identity(item: ArchivedShoppingListItem) -> tuple[UUID4 | None, str | None]:
        """
        The same-name identity used for conflict detection.

        Two items are the "same" entry when they point at the same ingredient food, or (for free-text
        items without a food) when their notes match. This mirrors how the shopping list distinguishes
        entries when merging new items into an existing list.
        """
        return item.food_id, item.note

    def _load_batch(self, batch_id: UUID4) -> ShoppingListCleanupBatch:
        # the repo is household-scoped, so another household's batch simply isn't found
        batch = self.repos.shopping_list_cleanup_batches.get_one(batch_id)
        if batch is None:
            raise not_found()
        stmt = (
            select(ShoppingListCleanupBatch)
            .where(ShoppingListCleanupBatch.id == batch_id)
            .options(
                selectinload(ShoppingListCleanupBatch.archived_items)
                .selectinload(ArchivedShoppingListItem.recipe_references),
                selectinload(ShoppingListCleanupBatch.archived_items).selectinload(
                    ArchivedShoppingListItem.extras
                ),
                selectinload(ShoppingListCleanupBatch.archived_items).joinedload(ArchivedShoppingListItem.food),
                selectinload(ShoppingListCleanupBatch.archived_items).joinedload(ArchivedShoppingListItem.unit),
                selectinload(ShoppingListCleanupBatch.archived_items).joinedload(ArchivedShoppingListItem.label),
            )
        )
        return self.session.execute(stmt).unique().scalars().one()

    def restore_batch(
        self, batch_id: UUID4, *, now: datetime | None = None
    ) -> ShoppingListCleanupBatchRestoreOut:
        """
        Restore a pending cleanup batch into its original shopping list.

        Repeated calls are idempotent: rows already restored are not recreated, and every call
        re-checks conflicts against the list's current contents. An archived row is skipped (and
        kept) whenever a same-named item now exists on the target list, so a restore never overwrites
        items created or re-edited after the cleanup.
        """
        now = now or datetime.now(UTC)
        batch = self._load_batch(batch_id)

        if batch.status == ShoppingListCleanupBatchStatus.pending:
            if now > batch.expires_at:
                # the window lapsed before the restore request arrived; the purge task owns it now
                raise not_found()
        elif batch.status != ShoppingListCleanupBatchStatus.restored:
            raise not_found()

        restored: list[ArchivedShoppingListItem] = []
        skipped: list[ArchivedShoppingListItem] = []

        archived_items = [
            item
            for item in batch.archived_items
            if item.status == ArchivedShoppingListItemStatus.archived
        ]

        # group by target list so conflict detection only scans each list once
        list_ids = {item.shopping_list_id for item in archived_items}
        live_identities_by_list: dict[UUID4 | None, set[tuple[UUID4 | None, str | None]]] = {}
        for list_id in list_ids:
            if list_id is None:
                live_identities_by_list[None] = set()
                continue
            live_items = self.session.execute(
                select(ShoppingListItem).where(ShoppingListItem.shopping_list_id == list_id)
            ).scalars().all()
            live_identities_by_list[list_id] = {
                (live_item.food_id, live_item.note) for live_item in live_items
            }

        for archived in archived_items:
            target_list_id = archived.shopping_list_id
            # the original list is gone, or a same-named item now occupies the entry: don't overwrite
            if target_list_id is None or self.session.get(ShoppingList, target_list_id) is None:
                archived.status = ArchivedShoppingListItemStatus.skipped_conflict
                skipped.append(archived)
                continue

            identities = live_identities_by_list[target_list_id]
            identity = self._identity(archived)
            if identity in identities:
                archived.status = ArchivedShoppingListItemStatus.skipped_conflict
                skipped.append(archived)
                continue

            restored_item = ShoppingListItem(
                session=self.session,
                id=archived.original_item_id,
                shopping_list_id=target_list_id,
                is_ingredient=archived.is_ingredient,
                position=archived.position,
                checked=archived.checked,
                quantity=archived.quantity,
                note=archived.note,
                is_food=archived.is_food,
                unit_id=archived.unit_id,
                food_id=archived.food_id,
                label_id=archived.label_id,
            )
            self.session.add(restored_item)
            self.session.flush()

            for extra in archived.extras:
                # write to the live extras table; the archived snapshot row stays untouched
                live_extra = ShoppingListItemExtras(key=extra.key_name, value=extra.value)
                live_extra.shopping_list_item_id = restored_item.id
                self.session.add(live_extra)

            for ref in archived.recipe_references:
                self.session.add(
                    ShoppingListItemRecipeReference(
                        session=self.session,
                        shopping_list_item_id=restored_item.id,
                        recipe_id=ref.recipe_id,
                        recipe_quantity=ref.recipe_quantity,
                        recipe_scale=ref.recipe_scale,
                        recipe_note=ref.recipe_note,
                    )
                )

            archived.status = ArchivedShoppingListItemStatus.restored
            identities.add(identity)
            restored.append(archived)

            shopping_list = self.session.get(ShoppingList, target_list_id)
            if shopping_list is not None:
                shopping_list.updated_at = now

        batch.status = ShoppingListCleanupBatchStatus.restored
        batch.restored_at = now
        self.session.commit()
        self.session.expire_all()

        refreshed = self._load_batch(batch_id)
        return ShoppingListCleanupBatchRestoreOut(
            batch=ShoppingListCleanupBatchOut.model_validate(refreshed),
            restored_items=[ArchivedShoppingListItemOut.model_validate(item) for item in restored],
            skipped_items=[ArchivedShoppingListItemOut.model_validate(item) for item in skipped],
        )

    # ------------------------------------------------------------------
    # Purge
    # ------------------------------------------------------------------

    def purge_expired_batches(self, now: datetime | None = None) -> int:
        """
        Physically delete pending batches whose undo window elapsed, along with their archived rows.

        Runs unscoped across every group/household because it is scheduled server-side. Returns the
        number of purged batches.
        """
        from mealie.repos.repository_shopping_list import UnscopedRepositoryShoppingListCleanupBatches

        now = now or datetime.now(UTC)
        unscoped_batches = UnscopedRepositoryShoppingListCleanupBatches(
            self.session,
            "id",
            ShoppingListCleanupBatch,
            ShoppingListCleanupBatchOut,
            group_id=None,
        )
        expired = unscoped_batches.get_expired_batches(now)
        for batch in expired:
            batch.status = ShoppingListCleanupBatchStatus.purged
            batch.purged_at = now
            # ORM delete so the archived item/recipe/extra cascades run
            self.session.delete(batch)

        if expired:
            self.session.commit()
        return len(expired)

    # ------------------------------------------------------------------
    # Reads
    # ------------------------------------------------------------------

    def list_batches(self, pagination: PaginationQuery) -> PaginationBase:
        return self.repos.shopping_list_cleanup_batches.page_all(pagination)

    def get_batch(self, batch_id: UUID4) -> ShoppingListCleanupBatchOut:
        batch = self.repos.shopping_list_cleanup_batches.get_one(batch_id)
        if batch is None:
            raise not_found()
        return batch
