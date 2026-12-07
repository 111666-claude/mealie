"""Pydantic schemas for the household daily digest feature."""

from datetime import date, datetime, time
from typing import Literal

from pydantic import UUID4, Field

from mealie.schema._mealie import MealieModel
from mealie.schema._mealie.mealie_model import MealieOutModel

# Delivery state machine for ``digest_send_records.status``.
DIGEST_STATUS_SENT = "sent"
DIGEST_STATUS_FAILED = "failed"
DIGEST_STATUS_EMPTY = "empty"

# Outcome of a single send attempt / idempotent lookup returned by the service.
DIGEST_OUTCOME_SENT = "sent"
DIGEST_OUTCOME_ALREADY_SENT = "already_sent"
DIGEST_OUTCOME_EMPTY = "empty"
DIGEST_OUTCOME_FAILED = "failed"
DIGEST_OUTCOME_SKIPPED = "skipped"


class DigestConfigUpdate(MealieModel):
    """Household-facing digest configuration (only the digest knobs)."""

    daily_digest_enabled: bool = False
    daily_digest_time: time = Field(default=time(hour=8, minute=0))


class DigestConfigOut(DigestConfigUpdate, MealieOutModel):
    household_id: UUID4
    model_config = {"from_attributes": True}


class DigestSendRequest(MealieModel):
    """Optional body for the manual send endpoint."""

    # Date whose local-day events are summarized. Defaults to the caller's previous local day.
    digest_date: date | None = None


class DigestItemOut(MealieOutModel):
    """One merged object line in a digest email."""

    object_type: str
    object_key: str
    # Final operation of the merged sequence: create | update | delete.
    action: str
    title: str
    url: str | None = None
    # Extra context, e.g. the meal-plan date ("2026-12-06") or entry type.
    detail: str | None = None

    event_count: int = 0
    update_count: int = 0
    # Chronological operation sequence, kept for explainability (e.g. create, update, update, update).
    operations: list[str] = Field(default_factory=list)
    actor_names: list[str] = Field(default_factory=list)
    last_actor_name: str | None = None

    first_at: datetime | None = None
    last_at: datetime | None = None


class DigestContentOut(MealieOutModel):
    digest_date: date
    timezone_name: str
    household_id: UUID4
    household_name: str
    recipient_email: str
    recipient_name: str | None = None
    event_count: int = 0
    items: list[DigestItemOut] = Field(default_factory=list)


class DigestSendResultOut(MealieOutModel):
    user_id: UUID4
    digest_date: date
    outcome: Literal["sent", "already_sent", "empty", "failed", "skipped"]
    email_to: str | None = None
    item_count: int = 0
    event_count: int = 0
    attempts: int = 0
    error: str | None = None


class DigestSendResponse(MealieOutModel):
    digest_date: date
    results: list[DigestSendResultOut] = Field(default_factory=list)
