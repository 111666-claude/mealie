"""Daily digest aggregation and delivery.

The service turns the durable ``digest_events`` log into one merged summary per recipient
per local calendar date, re-checks object visibility at send time, renders an email,
and records delivery state in ``digest_send_records`` so a date is never emailed twice
while failed attempts remain retryable.

Date semantics: a digest for local date ``D`` covers events whose UTC instant falls in
``[D 00:00, D+1 00:00)`` in the recipient's timezone. The scheduled sweep sends date
``D = local_today - 1`` once the household's configured send time has passed locally
(i.e. a morning/evening recap of the completed day).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from datetime import time as dtime
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from mealie.core.config import get_app_settings
from mealie.core.root_logger import get_logger
from mealie.db.models.group import Group
from mealie.db.models.household.digest import DigestEventModel, DigestSendRecordModel
from mealie.db.models.household.household import Household
from mealie.db.models.household.mealplan import GroupMealPlan
from mealie.db.models.household.preferences import DEFAULT_DIGEST_SEND_TIME, HouseholdPreferencesModel
from mealie.db.models.recipe.recipe import RecipeModel
from mealie.db.models.users.users import User
from mealie.services.digest.mailer import DigestMailer, DigestSender
from mealie.services.event_bus_service.event_types import EventOperation
from mealie.services.urls import recipe_url

logger = get_logger()

DIGEST_BACKLOG_DAYS = 4


def resolve_timezone(tz_name: str | None) -> ZoneInfo:
    """Resolve a stored IANA timezone, falling back to UTC for missing/invalid values."""
    if not tz_name:
        return ZoneInfo("UTC")
    try:
        return ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        logger.warning("Unknown digest timezone %r; falling back to UTC", tz_name)
        return ZoneInfo("UTC")


def local_day_bounds_utc(digest_date: date, tz: ZoneInfo) -> tuple[datetime, datetime]:
    """Return the UTC half-open interval ``[start, end)`` covering one local calendar day."""
    start_local = datetime.combine(digest_date, dtime.min, tzinfo=tz)
    end_local = start_local + timedelta(days=1)
    return start_local.astimezone(UTC), end_local.astimezone(UTC)


@dataclass(slots=True)
class DigestItem:
    object_type: str
    object_key: str
    action: str
    title: str
    event_count: int = 0
    update_count: int = 0
    operations: list[str] = field(default_factory=list)
    actor_names: list[str] = field(default_factory=list)
    last_actor_name: str | None = None
    first_at: datetime | None = None
    last_at: datetime | None = None
    recipe_id: UUID | None = None
    mealplan_id: int | None = None
    object_slug: str | None = None
    detail: str | None = None
    url: str | None = None


@dataclass(slots=True)
class DigestContent:
    user_id: UUID
    recipient_email: str
    household_id: UUID
    household_name: str
    digest_date: date
    timezone_name: str
    items: list[DigestItem]
    event_count: int
    recipient_name: str | None = None


@dataclass(slots=True)
class DigestSendResult:
    user_id: UUID
    digest_date: date
    outcome: str
    email_to: str | None = None
    item_count: int = 0
    event_count: int = 0
    attempts: int = 0
    error: str | None = None


class DailyDigestService:
    def __init__(
        self,
        session: Session,
        sender: DigestSender | None = None,
        mailer: DigestMailer | None = None,
    ) -> None:
        self.session = session
        self.mailer = mailer or DigestMailer(sender=sender)
        self.settings = get_app_settings()

    # ------------------------------------------------------------------ aggregation

    def _query_events(self, household_id: UUID, start_utc: datetime, end_utc: datetime) -> list[DigestEventModel]:
        stmt = (
            select(DigestEventModel)
            .where(
                DigestEventModel.household_id == household_id,
                DigestEventModel.occurred_at >= start_utc,
                DigestEventModel.occurred_at < end_utc,
            )
            .order_by(DigestEventModel.occurred_at.asc(), DigestEventModel.created_at.asc(), DigestEventModel.id.asc())
        )
        return list(self.session.execute(stmt).scalars().all())

    def _merge_events(self, events: list[DigestEventModel], user: User) -> list[DigestItem]:
        groups: dict[str, list[DigestEventModel]] = {}
        for event in events:
            groups.setdefault(event.object_key, []).append(event)

        group_slug: str | None = None
        group = self.session.get(Group, user.group_id)
        if group is not None:
            group_slug = group.slug

        items: list[DigestItem] = []
        for object_key, group_events in groups.items():
            group_events.sort(key=lambda e: (e.occurred_at or e.created_at or datetime.min.replace(tzinfo=UTC), e.id))
            first = group_events[0]
            last = group_events[-1]

            operations = [e.operation for e in group_events]
            update_count = sum(1 for op in operations if op == EventOperation.update.value)

            actor_names: list[str] = []
            for event in group_events:
                name = event.actor_name
                if name and name not in actor_names:
                    actor_names.append(name)

            title = None
            for event in reversed(group_events):
                if event.object_name:
                    title = event.object_name
                    break
            if title is None:
                title = last.object_slug or object_key

            item = DigestItem(
                object_type=last.object_type,
                object_key=object_key,
                action=last.operation,
                title=title,
                event_count=len(group_events),
                update_count=update_count,
                operations=operations,
                actor_names=actor_names,
                last_actor_name=last.actor_name or (actor_names[-1] if actor_names else None),
                first_at=first.occurred_at,
                last_at=last.occurred_at,
                object_slug=last.object_slug,
            )

            if last.object_type == "recipe":
                item.recipe_id = UUID(last.object_id) if last.object_id else None
                if group_slug and last.object_slug:
                    item.url = recipe_url(group_slug, last.object_slug, self.settings.BASE_URL)
            elif last.object_type == "mealplan":
                try:
                    item.mealplan_id = int(last.object_id) if last.object_id else None
                except TypeError, ValueError:
                    item.mealplan_id = None
                if last.object_date is not None:
                    item.detail = (
                        last.object_date.isoformat()
                        if hasattr(last.object_date, "isoformat")
                        else str(last.object_date)
                    )

            items.append(item)

        # Stable order: creations first, then updates, then deletes; title tie-break.
        action_order = {EventOperation.create.value: 0, EventOperation.update.value: 1, EventOperation.delete.value: 2}
        items.sort(key=lambda i: (action_order.get(i.action, 3), i.title.lower(), i.object_key))
        return items

    def _can_view_item(self, user: User, item: DigestItem) -> bool:
        """Send-time permission re-check for one merged object.

        The event window is already scoped to the recipient's current household, so the
        remaining question is whether the object is still accessible to that user through
        the household-scoped data layer. Delete lines are kept because the deletion itself
        is the change being reported; household membership is the permission boundary.
        """
        if item.action == EventOperation.delete.value:
            return True

        if item.object_type == "recipe":
            conditions = [RecipeModel.household_id == user.household_id]
            if item.recipe_id is not None:
                conditions.append(RecipeModel.id == item.recipe_id)
            elif item.object_slug:
                conditions.append(RecipeModel.slug == item.object_slug)
            else:
                return False
            stmt = select(RecipeModel.id).where(*conditions).limit(1)
            return self.session.execute(stmt).first() is not None

        if item.object_type == "mealplan":
            if item.mealplan_id is None:
                return False
            stmt = (
                select(GroupMealPlan.id)
                .join(User, GroupMealPlan.user_id == User.id)
                .where(GroupMealPlan.id == item.mealplan_id, User.household_id == user.household_id)
                .limit(1)
            )
            return self.session.execute(stmt).first() is not None

        # Unknown object kinds are not digestable.
        return False

    def build_content(self, user: User, digest_date: date) -> DigestContent | None:
        """Build the merged digest for ``user`` for the given local date, or None if empty."""
        if not user.household_id:
            return None

        tz = resolve_timezone(user.timezone)
        start_utc, end_utc = local_day_bounds_utc(digest_date, tz)
        events = self._query_events(user.household_id, start_utc, end_utc)
        if not events:
            return None

        items = self._merge_events(events, user)
        visible_items = [item for item in items if self._can_view_item(user, item)]
        if not visible_items:
            return None

        household = self.session.get(Household, user.household_id)
        household_name = household.name if household else "Mealie"

        return DigestContent(
            user_id=user.id,
            recipient_email=user.email or "",
            household_id=user.household_id,
            household_name=household_name,
            digest_date=digest_date,
            timezone_name=str(tz),
            items=visible_items,
            event_count=sum(item.event_count for item in visible_items),
            recipient_name=user.full_name,
        )

    # ------------------------------------------------------------------ delivery ledger

    def _get_record(self, user_id: UUID, digest_date: date) -> DigestSendRecordModel | None:
        stmt = select(DigestSendRecordModel).where(
            DigestSendRecordModel.user_id == user_id,
            DigestSendRecordModel.digest_date == digest_date,
        )
        return self.session.execute(stmt).scalars().one_or_none()

    def _upsert_record(
        self,
        record: DigestSendRecordModel | None,
        *,
        user: User,
        digest_date: date,
        status: str,
        attempts: int,
        now: datetime,
        email_to: str | None,
        subject: str | None,
        event_count: int,
        item_count: int,
        error: str | None,
        sent: bool,
    ) -> DigestSendRecordModel:
        if record is None:
            record = DigestSendRecordModel(
                session=self.session,
                user_id=user.id,
                household_id=user.household_id,
                digest_date=digest_date,
            )
            self.session.add(record)

        record.status = status
        record.attempts = attempts
        record.last_attempt_at = now
        record.email_to = email_to
        record.subject = subject
        record.event_count = event_count
        record.item_count = item_count
        record.error = error
        if sent:
            record.sent_at = now

        try:
            self.session.commit()
        except IntegrityError:
            # A concurrent worker won the unique (user, date) insert; re-read the winner.
            self.session.rollback()
            existing = self._get_record(user.id, digest_date)
            if existing is not None:
                return existing
            raise
        return record

    def send_for_user(
        self,
        user_id: UUID,
        digest_date: date,
        *,
        now: datetime | None = None,
    ) -> DigestSendResult:
        """Build and send one user's digest for ``digest_date`` with idempotent ledgering."""
        now = now or datetime.now(UTC)
        user = self.session.get(User, user_id)
        if user is None:
            return DigestSendResult(user_id=user_id, digest_date=digest_date, outcome="skipped", error="user not found")
        if not user.email:
            return DigestSendResult(
                user_id=user.id, digest_date=digest_date, outcome="skipped", error="user has no email address"
            )

        record = self._get_record(user.id, digest_date)
        if record is not None and record.status == "sent":
            return DigestSendResult(
                user_id=user.id,
                digest_date=digest_date,
                outcome="already_sent",
                email_to=record.email_to,
                item_count=record.item_count,
                event_count=record.event_count,
                attempts=record.attempts,
            )
        if record is not None and record.status == "empty":
            return DigestSendResult(
                user_id=user.id,
                digest_date=digest_date,
                outcome="empty",
                email_to=record.email_to,
                attempts=record.attempts,
            )

        content = self.build_content(user, digest_date)
        previous_attempts = record.attempts if record is not None else 0

        if content is None:
            self._upsert_record(
                record,
                user=user,
                digest_date=digest_date,
                status="empty",
                attempts=previous_attempts,
                now=now,
                email_to=user.email,
                subject=None,
                event_count=0,
                item_count=0,
                error=None,
                sent=False,
            )
            return DigestSendResult(
                user_id=user.id,
                digest_date=digest_date,
                outcome="empty",
                email_to=user.email,
                attempts=previous_attempts,
            )

        subject = self.mailer.render_subject(content)
        error: str | None = None
        ok = False
        try:
            ok = self.mailer.send(content)
            if not ok:
                error = "email sender returned False"
        except Exception as exc:  # noqa: BLE001 - any transport/render failure is retryable
            error = f"{type(exc).__name__}: {exc}"
            logger.exception("Daily digest send failed for user=%s date=%s", user.id, digest_date)

        attempts = previous_attempts + 1
        if ok:
            self._upsert_record(
                record,
                user=user,
                digest_date=digest_date,
                status="sent",
                attempts=attempts,
                now=now,
                email_to=user.email,
                subject=subject,
                event_count=content.event_count,
                item_count=len(content.items),
                error=None,
                sent=True,
            )
            return DigestSendResult(
                user_id=user.id,
                digest_date=digest_date,
                outcome="sent",
                email_to=user.email,
                item_count=len(content.items),
                event_count=content.event_count,
                attempts=attempts,
            )

        self._upsert_record(
            record,
            user=user,
            digest_date=digest_date,
            status="failed",
            attempts=attempts,
            now=now,
            email_to=user.email,
            subject=subject,
            event_count=content.event_count,
            item_count=len(content.items),
            error=(error or "send failed")[:2000],
            sent=False,
        )
        return DigestSendResult(
            user_id=user.id,
            digest_date=digest_date,
            outcome="failed",
            email_to=user.email,
            item_count=len(content.items),
            event_count=content.event_count,
            attempts=attempts,
            error=error,
        )

    # ------------------------------------------------------------------ household / sweep

    def _household_members(self, household_id: UUID) -> list[User]:
        stmt = select(User).where(User.household_id == household_id, User.email.is_not(None))
        return list(self.session.execute(stmt).scalars().all())

    @staticmethod
    def due_digest_date(user: User, send_time: dtime, now: datetime) -> date:
        """The local date whose digest is due at ``now`` for the user's timezone/config time."""
        tz = resolve_timezone(user.timezone)
        local_now = now.astimezone(tz)
        today_local = local_now.date()
        scheduled_today = datetime.combine(today_local, send_time, tzinfo=tz)
        if local_now >= scheduled_today:
            # The completed day just before today's send slot.
            return today_local - timedelta(days=1)
        # Today's slot has not arrived yet; the latest completed slot recap is two days back.
        return today_local - timedelta(days=2)

    def send_for_household(
        self,
        household_id: UUID,
        digest_date: date | None = None,
        *,
        now: datetime | None = None,
        preferences: HouseholdPreferencesModel | None = None,
    ) -> list[DigestSendResult]:
        """Send digests to every household member.

        With an explicit ``digest_date`` (manual trigger / tests) that same calendar date is
        bucketed per recipient timezone. Without it, each member gets the date currently due
        according to their timezone and the household's configured send time; recent failed
        records are retried in the same pass.
        """
        now = now or datetime.now(UTC)
        members = self._household_members(household_id)
        if not members:
            return []

        if preferences is None:
            preferences = self.session.get(HouseholdPreferencesModel, household_id)

        results: list[DigestSendResult] = []
        for user in members:
            dates: list[date] = []
            if digest_date is not None:
                dates.append(digest_date)
            else:
                send_time = (preferences.daily_digest_time if preferences else None) or DEFAULT_DIGEST_SEND_TIME
                dates.append(self.due_digest_date(user, send_time, now))
                # Retry anything that failed recently (covers transport outages and missed ticks).
                failed_stmt = select(DigestSendRecordModel.digest_date).where(
                    DigestSendRecordModel.user_id == user.id,
                    DigestSendRecordModel.status == "failed",
                    DigestSendRecordModel.digest_date >= now.date() - timedelta(days=DIGEST_BACKLOG_DAYS),
                )
                for failed_date in self.session.execute(failed_stmt).scalars().all():
                    if failed_date not in dates:
                        dates.append(failed_date)

            for target_date in dates:
                results.append(self.send_for_user(user.id, target_date, now=now))

        return results

    def run_due(self, *, now: datetime | None = None) -> list[DigestSendResult]:
        """Scheduled entry point: sweep every household with digest enabled."""
        now = now or datetime.now(UTC)
        prefs = list(
            self.session.execute(
                select(HouseholdPreferencesModel).where(HouseholdPreferencesModel.daily_digest_enabled.is_(True))
            )
            .scalars()
            .all()
        )

        results: list[DigestSendResult] = []
        for pref in prefs:
            try:
                results.extend(self.send_for_household(pref.household_id, now=now, preferences=pref))
            except Exception:  # noqa: BLE001 - one household must not stop the sweep
                logger.exception("Daily digest sweep failed for household=%s", pref.household_id)
        sent = sum(1 for r in results if r.outcome == "sent")
        failed = sum(1 for r in results if r.outcome == "failed")
        logger.info(
            "Daily digest sweep complete: %d send(s), %d failure(s), %d total result(s)",
            sent,
            failed,
            len(results),
        )
        return results
