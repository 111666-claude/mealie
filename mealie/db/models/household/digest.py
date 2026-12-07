"""Persistent records backing the household daily digest.

``DigestEventModel`` is an append-only log of the recipe / meal-plan change events
that the event bus published. Keeping the log in the database (rather than relying on
the in-memory bus) lets the daily job aggregate a whole local day and survive restarts.

``DigestSendRecordModel`` is the per-recipient, per-digest-date delivery ledger. Its
``(user_id, digest_date)`` unique constraint is what makes a digest at-most-once for a
date while still allowing a failed delivery to be retried.
"""

from datetime import date, datetime
from typing import TYPE_CHECKING

import sqlalchemy as sa
from sqlalchemy import Date, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from .._model_base import BaseMixins, SqlAlchemyBase
from .._model_utils.auto_init import auto_init
from .._model_utils.datetime import NaiveDateTime
from .._model_utils.guid import GUID

if TYPE_CHECKING:
    pass


class DigestEventModel(SqlAlchemyBase, BaseMixins):
    """One recorded change event for a single digestable object."""

    __tablename__ = "digest_events"
    __table_args__ = (
        # A bus event can expand to several rows (bulk recipe updates); the pair keeps
        # every expanded object row idempotent if the same event is recorded twice.
        UniqueConstraint("event_id", "object_key", name="uq_digest_events_event_object"),
        sa.Index("ix_digest_events_household_occurred", "household_id", "occurred_at"),
        sa.Index("ix_digest_events_household_object", "household_id", "object_key"),
    )

    id: Mapped[GUID] = mapped_column(GUID, primary_key=True, default=GUID.generate)

    group_id: Mapped[GUID] = mapped_column(GUID, ForeignKey("groups.id"), nullable=False, index=True)
    household_id: Mapped[GUID] = mapped_column(GUID, ForeignKey("households.id"), nullable=False, index=True)

    # The event bus event id (Event.event_id), as a string because GUID columns vary by dialect.
    event_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    document_type: Mapped[str] = mapped_column(String(64), nullable=False)
    operation: Mapped[str] = mapped_column(String(16), nullable=False)

    # Merge identity for "same object edited several times in one day". Prefer the stable
    # object id so a recipe rename (which changes its slug) still collapses into one item.
    object_type: Mapped[str] = mapped_column(String(32), nullable=False)  # "recipe" | "mealplan"
    object_key: Mapped[str] = mapped_column(String(255), nullable=False)
    object_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    object_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    object_slug: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # Typed context date for dated objects (meal-plan entries); kept as a scalar so backup
    # export/restore handles it through the normal date column registry.
    object_date: Mapped[date | None] = mapped_column(Date, nullable=True)

    # Stored as UTC (NaiveDateTime strips tzinfo on the way in and re-attaches UTC on read).
    occurred_at: Mapped[datetime] = mapped_column(NaiveDateTime, nullable=False, index=True)

    actor_user_id: Mapped[GUID | None] = mapped_column(GUID, ForeignKey("users.id"), nullable=True)
    actor_name: Mapped[str | None] = mapped_column(String(255), nullable=True)

    @auto_init()
    def __init__(self, **_) -> None:
        pass


class DigestSendRecordModel(SqlAlchemyBase, BaseMixins):
    """Delivery state for one recipient's digest of one local calendar date."""

    __tablename__ = "digest_send_records"
    __table_args__ = (
        UniqueConstraint("user_id", "digest_date", name="uq_digest_send_records_user_date"),
        sa.Index("ix_digest_send_records_household_date", "household_id", "digest_date"),
    )

    id: Mapped[GUID] = mapped_column(GUID, primary_key=True, default=GUID.generate)

    user_id: Mapped[GUID] = mapped_column(GUID, ForeignKey("users.id"), nullable=False, index=True)
    household_id: Mapped[GUID] = mapped_column(GUID, ForeignKey("households.id"), nullable=False, index=True)
    digest_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)

    # "sent" = email delivered (terminal); "failed" = last attempt failed and may be retried;
    # "empty" = the day had no events visible to the recipient (terminal, no email).
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="failed")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    email_to: Mapped[str | None] = mapped_column(String(255), nullable=True)
    subject: Mapped[str | None] = mapped_column(String(255), nullable=True)
    event_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    item_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)

    sent_at: Mapped[datetime | None] = mapped_column(NaiveDateTime, nullable=True)
    last_attempt_at: Mapped[datetime | None] = mapped_column(NaiveDateTime, nullable=True)

    @auto_init()
    def __init__(self, **_) -> None:
        pass
