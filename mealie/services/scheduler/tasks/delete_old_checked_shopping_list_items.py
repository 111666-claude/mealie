from collections.abc import Callable

from pydantic import UUID4
from sqlalchemy import select
from sqlalchemy.orm import joinedload, selectinload

from mealie.db.db_setup import session_context
from mealie.db.models.household.shopping_list import ShoppingListItem
from mealie.repos.all_repositories import get_repositories
from mealie.routes.households.controller_shopping_lists import publish_list_item_events
from mealie.schema.household.group_shopping_list import (
    ShoppingListCleanupSource,
    ShoppingListItemOut,
    ShoppingListItemsCollectionOut,
)
from mealie.schema.response.pagination import OrderDirection, PaginationQuery
from mealie.schema.user.user import DEFAULT_INTEGRATION_ID
from mealie.services.event_bus_service.event_bus_service import EventBusService
from mealie.services.event_bus_service.event_types import EventDocumentDataBase, EventTypes
from mealie.services.household_services.shopping_list_cleanup import ShoppingListCleanupService
from mealie.services.household_services.shopping_lists import ShoppingListService

MAX_CHECKED_ITEMS = 100


def _create_publish_event(event_bus_service: EventBusService):
    def publish_event(
        event_type: EventTypes,
        document_data: EventDocumentDataBase,
        group_id: UUID4,
        household_id: UUID4 | None,
        message: str = "",
    ):
        event_bus_service.dispatch(
            integration_id=DEFAULT_INTEGRATION_ID,
            group_id=group_id,
            household_id=household_id,
            event_type=event_type,
            document_data=document_data,
            message=message,
        )

    return publish_event


def _load_checked_items(shopping_list_service: ShoppingListService, shopping_list_id: UUID4) -> list[ShoppingListItem]:
    """Checked items on a list, newest `updated_at` first, with the relationships archiving needs."""
    stmt = (
        select(ShoppingListItem)
        .where(ShoppingListItem.shopping_list_id == shopping_list_id)
        .where(ShoppingListItem.checked == True)  # noqa: E712 - SQLAlchemy boolean comparison
        .order_by(ShoppingListItem.updated_at.desc())
        .options(
            selectinload(ShoppingListItem.extras),
            selectinload(ShoppingListItem.recipe_references),
            selectinload(ShoppingListItem.food),
            selectinload(ShoppingListItem.unit),
            selectinload(ShoppingListItem.label),
            joinedload(ShoppingListItem.shopping_list),
        )
    )
    return list(shopping_list_service.repos.session.execute(stmt).unique().scalars().all())


def _trim_list_items(shopping_list_service: ShoppingListService, shopping_list_id: UUID4, event_publisher: Callable):
    pagination = PaginationQuery(
        page=1,
        per_page=-1,
        query_filter=f'shopping_list_id="{shopping_list_id}" AND checked=true',
        order_by="updated_at",
        order_direction=OrderDirection.desc,
    )
    query = shopping_list_service.list_items.page_all(pagination)
    if len(query.items) <= MAX_CHECKED_ITEMS:
        return

    items_to_archive = _load_checked_items(shopping_list_service, shopping_list_id)[MAX_CHECKED_ITEMS:]
    if not items_to_archive:
        return

    # capture the event payload before the rows are deleted by the archive
    archived_outs = [ShoppingListItemOut.model_validate(item) for item in items_to_archive]

    # Archive instead of hard-deleting: the batch stays restorable for the configured undo window.
    batch = shopping_list_service.cleanup_service.archive_items(
        items_to_archive, source=ShoppingListCleanupSource.scheduled
    )
    if batch is None:
        return

    publish_list_item_events(
        event_publisher,
        ShoppingListItemsCollectionOut(deleted_items=archived_outs),
    )


def delete_old_checked_list_items():
    with session_context() as session:
        repos = get_repositories(session)
        groups = repos.groups.page_all(PaginationQuery(page=1, per_page=-1)).items

        for group in groups:
            group_repos = get_repositories(session, group_id=group.id)
            households = group_repos.households.page_all(PaginationQuery(page=1, per_page=-1)).items
            event_bus_service = EventBusService(session=session)
            event_publisher = _create_publish_event(event_bus_service)

            for household in households:
                household_repos = get_repositories(session, group_id=group.id, household_id=household.id)

                shopping_list_service = ShoppingListService(household_repos)
                shopping_list_data = household_repos.group_shopping_lists.page_all(PaginationQuery(page=1, per_page=-1))
                for shopping_list in shopping_list_data.items:
                    _trim_list_items(
                        shopping_list_service,
                        shopping_list.id,
                        event_publisher,
                    )


def purge_expired_shopping_list_cleanup_batches():
    """Physically delete cleanup batches whose undo window has elapsed."""
    with session_context() as session:
        repos = get_repositories(session)
        ShoppingListCleanupService(repos).purge_expired_batches()
