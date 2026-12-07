"""Records digest-relevant bus events into the durable ``digest_events`` log.

The recorder is the single bridge between the in-memory event bus (which only feeds
Apprise/webhook listeners) and the daily digest aggregation. It runs inside the bus's
``_publish_event`` step with its own session, so it works both for request background
tasks and for scheduled dispatches. Failures here are logged and never break the
existing instant-notification listeners.
"""

from __future__ import annotations

from typing import Any

from pydantic import UUID4
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from mealie.core.root_logger import get_logger
from mealie.db.db_setup import session_context
from mealie.db.models.household.digest import DigestEventModel
from mealie.db.models.recipe.recipe import RecipeModel
from mealie.services.event_bus_service.event_types import (
    Event,
    EventMealplanData,
    EventOperation,
    EventRecipeBulkData,
    EventRecipeData,
    EventTypes,
)

logger = get_logger()

# Event types that contribute to the household daily digest. The operation is taken from
# the document payload where possible (bulk/timeline callers can disagree with the type).
_RECIPE_EVENT_TYPES: frozenset[EventTypes] = frozenset(
    {
        EventTypes.recipe_created,
        EventTypes.recipe_updated,
        EventTypes.recipe_deleted,
    }
)
_MEALPLAN_EVENT_TYPES: frozenset[EventTypes] = frozenset(
    {
        EventTypes.mealplan_entry_created,
        EventTypes.mealplan_entry_updated,
        EventTypes.mealplan_entry_deleted,
    }
)


def _operation_for(event: Event, fallback: EventOperation) -> str:
    data = event.document_data
    operation = getattr(data, "operation", None)
    if isinstance(operation, EventOperation):
        return operation.value
    return fallback.value


def _recipe_row_kwargs(
    event: Event,
    *,
    group_id: UUID4,
    household_id: UUID4,
    slug: str,
    recipe_id: UUID4 | str | None,
    recipe_name: str | None,
    session,
) -> dict[str, Any]:
    """Build the DigestEventModel kwargs for one recipe reference, resolving a missing id."""
    resolved_id = recipe_id
    resolved_name = recipe_name
    resolved_slug = slug

    if resolved_id is None or resolved_name is None:
        stmt = select(RecipeModel).where(
            RecipeModel.slug == slug,
            RecipeModel.household_id == household_id,
        )
        recipe = session.execute(stmt).scalars().one_or_none()
        if recipe is not None:
            resolved_id = resolved_id or recipe.id
            resolved_name = resolved_name or recipe.name
            resolved_slug = recipe.slug

    object_id = str(resolved_id) if resolved_id is not None else None
    object_key = f"recipe:{object_id}" if object_id else f"recipe-slug:{resolved_slug}"

    return {
        "group_id": group_id,
        "household_id": household_id,
        "event_id": str(event.event_id),
        "event_type": event.event_type.name,
        "document_type": event.document_data.document_type.value,
        "operation": _operation_for(event, EventOperation.update),
        "object_type": "recipe",
        "object_key": object_key,
        "object_id": object_id,
        "object_name": (resolved_name or resolved_slug)[:255] if (resolved_name or resolved_slug) else None,
        "object_slug": resolved_slug[:255] if resolved_slug else None,
        "object_date": None,
        "occurred_at": event.timestamp,
        "actor_user_id": event.actor_user_id,
        "actor_name": event.actor_name,
    }


def _mealplan_row_kwargs(
    event: Event,
    data: EventMealplanData,
    *,
    group_id: UUID4,
    household_id: UUID4,
) -> dict[str, Any]:
    object_id = str(data.mealplan_id)
    # The meal-plan entry's display name is the recipe it references; fall back to the date.
    name = data.recipe_name or f"Meal plan {data.date.isoformat()}"
    return {
        "group_id": group_id,
        "household_id": household_id,
        "event_id": str(event.event_id),
        "event_type": event.event_type.name,
        "document_type": data.document_type.value,
        "operation": data.operation.value,
        "object_type": "mealplan",
        "object_key": f"mealplan:{object_id}",
        "object_id": object_id,
        "object_name": name[:255] if name else None,
        "object_slug": data.recipe_slug,
        "object_date": data.date,
        "occurred_at": event.timestamp,
        "actor_user_id": event.actor_user_id,
        "actor_name": event.actor_name,
    }


def _row_kwargs_for_event(event: Event, *, group_id: UUID4, household_id: UUID4, session) -> list[dict[str, Any]]:
    """Return one or more persisted rows for the event (bulk recipe events expand)."""
    data = event.document_data

    if event.event_type in _RECIPE_EVENT_TYPES:
        if isinstance(data, EventRecipeData):
            operation_fallback = {
                EventTypes.recipe_created: EventOperation.create,
                EventTypes.recipe_updated: EventOperation.update,
                EventTypes.recipe_deleted: EventOperation.delete,
            }[event.event_type]
            # Recompute operation with the type fallback for this branch.
            row = _recipe_row_kwargs(
                event,
                group_id=group_id,
                household_id=household_id,
                slug=data.recipe_slug,
                recipe_id=data.recipe_id,
                recipe_name=data.recipe_name,
                session=session,
            )
            if not isinstance(data.operation, EventOperation):
                row["operation"] = operation_fallback.value
            return [row]

        if isinstance(data, EventRecipeBulkData):
            fallback = EventOperation.update
            rows: list[dict[str, Any]] = []
            for slug in data.recipe_slugs:
                row = _recipe_row_kwargs(
                    event,
                    group_id=group_id,
                    household_id=household_id,
                    slug=slug,
                    recipe_id=None,
                    recipe_name=None,
                    session=session,
                )
                row["operation"] = (
                    data.operation.value if isinstance(data.operation, EventOperation) else fallback.value
                )
                rows.append(row)
            return rows

    if event.event_type in _MEALPLAN_EVENT_TYPES and isinstance(data, EventMealplanData):
        return [_mealplan_row_kwargs(event, data, group_id=group_id, household_id=household_id)]

    return []


def record_digest_event(event: Event, group_id: UUID4, household_id: UUID4) -> int:
    """Persist the event's digest rows. Returns the number of rows written. Best-effort by design."""
    try:
        with session_context() as session:
            rows = _row_kwargs_for_event(event, group_id=group_id, household_id=household_id, session=session)
            written = 0
            for kwargs in rows:
                existing = session.execute(
                    select(DigestEventModel.id).where(
                        DigestEventModel.event_id == kwargs["event_id"],
                        DigestEventModel.object_key == kwargs["object_key"],
                    )
                ).first()
                if existing is not None:
                    continue
                session.add(DigestEventModel(session=session, **kwargs))
                try:
                    session.commit()
                except IntegrityError:
                    # Concurrent/duplicate recording of the same (event, object) pair.
                    session.rollback()
                    continue
                written += 1
            return written
    except Exception:
        logger.exception(
            "Failed to record digest event event_id=%s type=%s household=%s",
            event.event_id,
            event.event_type.name,
            household_id,
        )
        return 0
