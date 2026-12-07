"""End-to-end verification for the household daily digest feature.

Covers the acceptance scenario from the task:

* a frozen clock drives event timestamps and date boundaries;
* one recipe is edited three times and collapses to a single explainable digest line;
* two users in different households (cross-household) only ever see their own events;
* captured emails are asserted on content, recipient count, and local-date boundaries;
* a failing send is retried while a successful date is never emailed twice;
* households with the digest disabled keep the ordinary event-bus instant path;
* the config API enforces household-manage permissions.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime
from datetime import time as dtime
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from freezegun import freeze_time
from sqlalchemy import select

from mealie.db.db_setup import session_context
from mealie.db.models.household.digest import DigestEventModel, DigestSendRecordModel
from mealie.db.models.household.preferences import HouseholdPreferencesModel
from mealie.repos.all_repositories import get_repositories
from mealie.services.digest.service import DailyDigestService
from mealie.services.event_bus_service.event_bus_service import EventBusService
from mealie.services.event_bus_service.event_types import (
    Event,
    EventBusMessage,
    EventOperation,
    EventRecipeData,
    EventTypes,
)
from tests import utils
from tests.utils import api_routes
from tests.utils.factories import random_email, random_string, user_registration_factory

DIGEST_DATE = date(2026, 12, 6)


# --------------------------------------------------------------------------- #
# Test doubles
# --------------------------------------------------------------------------- #


@dataclass
class CapturedEmail:
    to: str
    subject: str
    html: str


class RecordingSender:
    """In-memory SMTP replacement: captures rendered emails and can script failures."""

    def __init__(self, *, fail_times: int = 0, raise_error: bool = False) -> None:
        self.messages: list[CapturedEmail] = []
        self.calls: list[tuple[str, str]] = []
        self._fail_remaining = fail_times
        self._raise_error = raise_error

    def send(self, email_to: str, subject: str, html: str) -> bool:
        self.calls.append((email_to, subject))
        if self._raise_error:
            raise RuntimeError("simulated SMTP outage")
        if self._fail_remaining > 0:
            self._fail_remaining -= 1
            return False
        self.messages.append(CapturedEmail(to=email_to, subject=subject, html=html))
        return True

    def for_recipient(self, address: str) -> list[CapturedEmail]:
        return [message for message in self.messages if message.to == address]


@dataclass
class DigestUser:
    email: str
    user_id: UUID
    group_id: UUID
    household_id: UUID
    token: dict[str, str]
    username: str
    full_name: str
    password: str


def register_digest_user(
    api_client: TestClient,
    *,
    timezone: str | None = None,
    enabled: bool = True,
    send_time: str = "08:00",
) -> DigestUser:
    registration = user_registration_factory()
    response = api_client.post("/api/users/register", json=registration.model_dump(by_alias=True))
    assert response.status_code == 201, response.text

    token = utils.login(
        {"username": registration.username, "password": registration.password},
        api_client,
    )
    me = api_client.get(api_routes.users_self, headers=token)
    assert me.status_code == 200, me.text
    data = me.json()

    user = DigestUser(
        email=data["email"],
        user_id=UUID(data["id"]),
        group_id=UUID(data["groupId"]),
        household_id=UUID(data["householdId"]),
        token=token,
        username=registration.username,
        full_name=registration.full_name,
        password=registration.password,
    )

    if timezone is not None:
        with session_context() as session:
            repos = get_repositories(session, group_id=user.group_id, household_id=user.household_id)
            repos.users.patch(user.user_id, {"timezone": timezone})

    if enabled:
        config_response = api_client.put(
            "/api/households/digest/config",
            json={"dailyDigestEnabled": True, "dailyDigestTime": send_time},
            headers=token,
        )
        assert config_response.status_code == 200, config_response.text

    return user


def relogin_under_freeze(api_client: TestClient, user: DigestUser) -> None:
    """Mint a token whose issue time matches the active frozen clock.

    A token minted at real wall-clock time looks like it was issued in the future once the
    clock is frozen to an earlier instant, so authenticated requests inside a freeze must
    log in again while the freezer is active.
    """
    user.token = utils.login(
        {"username": user.username, "password": user.password},
        api_client,
    )


def create_same_group_household_user(
    api_client: TestClient, admin_token: dict[str, str], group_id: UUID, group_name: str
) -> DigestUser:
    """Create a second household (and its member) inside an existing group via the admin API."""
    household_name = random_string(12)
    household_response = api_client.post(
        api_routes.admin_households,
        json={"name": household_name, "groupId": str(group_id)},
        headers=admin_token,
    )
    assert household_response.status_code == 201, household_response.text

    email = random_email()
    username = random_string()
    full_name = random_string()
    create_data = {
        "fullName": full_name,
        "username": username,
        "email": email,
        "password": "useruser",
        "group": group_name,
        "household": household_name,
        "admin": False,
        "tokens": [],
    }
    user_response = api_client.post(api_routes.admin_users, json=create_data, headers=admin_token)
    assert user_response.status_code == 201, user_response.text

    token = utils.login({"username": email, "password": "useruser"}, api_client)
    me = api_client.get(api_routes.users_self, headers=token).json()
    user = DigestUser(
        email=me["email"],
        user_id=UUID(me["id"]),
        group_id=UUID(me["groupId"]),
        household_id=UUID(me["householdId"]),
        token=token,
        username=username,
        full_name=full_name,
        password="useruser",
    )

    # The admin-created member has no manage flags, so configure the digest via the repos.
    with session_context() as session:
        repos = get_repositories(session, group_id=user.group_id, household_id=user.household_id)
        repos.users.patch(user.user_id, {"timezone": "Asia/Shanghai"})
        repos.household_preferences.update(
            user.household_id,
            {"daily_digest_enabled": True, "daily_digest_time": dtime(hour=8, minute=0)},
        )
    return user


def create_recipe(api_client: TestClient, user: DigestUser, name: str) -> str:
    response = api_client.post(api_routes.recipes, json={"name": name}, headers=user.token)
    assert response.status_code == 201, response.text
    # The create endpoint declares response_model=str, so the JSON body is a quoted string.
    return response.json()


def patch_recipe_description(api_client: TestClient, user: DigestUser, slug: str, description: str) -> None:
    response = api_client.patch(
        f"{api_routes.recipes}/{slug}",
        json={"description": description},
        headers=user.token,
    )
    assert response.status_code == 200, response.text


def run_household_digest(user: DigestUser, digest_date: date, sender: RecordingSender) -> list:
    with session_context() as session:
        service = DailyDigestService(session, sender=sender)
        return service.send_for_household(user.household_id, digest_date)


def count_digest_events(household_id: UUID) -> int:
    with session_context() as session:
        return len(
            list(
                session.execute(select(DigestEventModel).where(DigestEventModel.household_id == household_id)).scalars()
            )
        )


def digest_records(user_id: UUID) -> list[DigestSendRecordModel]:
    with session_context() as session:
        return list(
            session.execute(select(DigestSendRecordModel).where(DigestSendRecordModel.user_id == user_id)).scalars()
        )


# --------------------------------------------------------------------------- #
# Headline scenario: frozen clock + three edits + cross-household isolation
# --------------------------------------------------------------------------- #


def test_digest_merges_three_edits_and_isolates_households(
    api_client: TestClient,
) -> None:
    user_a = register_digest_user(api_client, timezone="Asia/Shanghai")
    user_b = register_digest_user(api_client, timezone="UTC")

    recipe_a_name = f"A-Family Stew {random_string(6)}"
    recipe_b_name = f"B-Neighbor Pie {random_string(6)}"

    sender = RecordingSender()

    # --- Day D = 2026-12-06 in Asia/Shanghai (UTC window 12-05 16:00 .. 12-06 16:00) ---
    with freeze_time(datetime(2026, 12, 6, 1, 0, tzinfo=UTC)) as freezer:
        relogin_under_freeze(api_client, user_a)
        relogin_under_freeze(api_client, user_b)

        slug_a = create_recipe(api_client, user_a, recipe_a_name)

        # Same recipe edited three times through the real PATCH endpoint.
        for hour, minute, note in [(2, 0, "first edit"), (5, 0, "second edit"), (10, 0, "third edit")]:
            freezer.move_to(datetime(2026, 12, 6, hour, minute, tzinfo=UTC))
            patch_recipe_description(api_client, user_a, slug_a, note)

        # A different household's recipe, created during the same frozen day.
        create_recipe(api_client, user_b, recipe_b_name)

    # Both households' digests for the same calendar date, each with its own sender view.
    results_a = run_household_digest(user_a, DIGEST_DATE, sender)
    results_b = run_household_digest(user_b, DIGEST_DATE, sender)

    assert [r.outcome for r in results_a] == ["sent"]
    assert [r.outcome for r in results_b] == ["sent"]

    emails_a = sender.for_recipient(user_a.email)
    emails_b = sender.for_recipient(user_b.email)

    # Exactly one email per recipient for the date, regardless of the three edits.
    assert len(emails_a) == 1
    assert len(emails_b) == 1
    assert len(sender.messages) == 2

    html_a = emails_a[0].html
    html_b = emails_b[0].html

    # The three edits collapse to one item carrying an explainable edit count.
    assert html_a.count("data-digest-item=") == 1
    assert 'data-object-type="recipe"' in html_a
    assert 'data-action="update"' in html_a
    assert 'data-event-count="4"' in html_a  # 1 create + 3 updates
    assert 'data-update-count="3"' in html_a
    assert "Created and edited 3 times" in html_a
    assert recipe_a_name in html_a
    assert html_a.count(recipe_a_name) == 1  # title rendered once, not once per edit

    # Cross-household content boundary: neither email contains the other family's recipe.
    assert recipe_b_name not in html_a
    assert recipe_a_name not in html_b
    assert recipe_b_name in html_b
    assert html_b.count(recipe_b_name) == 1

    # Subject carries the aggregated date and the recipient-specific address is used.
    assert emails_a[0].subject == f"Mealie Daily Digest - {DIGEST_DATE.isoformat()}"
    assert emails_b[0].subject == f"Mealie Daily Digest - {DIGEST_DATE.isoformat()}"

    # The delivery ledger records exactly one sent row per user/date.
    records_a = digest_records(user_a.user_id)
    records_b = digest_records(user_b.user_id)
    assert len(records_a) == 1 and records_a[0].status == "sent"
    assert records_a[0].digest_date == DIGEST_DATE
    assert records_a[0].item_count == 1
    assert len(records_b) == 1 and records_b[0].status == "sent"

    # Re-running for the same date must not send again (same-date no-duplicate guarantee).
    again_a = run_household_digest(user_a, DIGEST_DATE, sender)
    again_b = run_household_digest(user_b, DIGEST_DATE, sender)
    assert [r.outcome for r in again_a] == ["already_sent"]
    assert [r.outcome for r in again_b] == ["already_sent"]
    assert len(sender.messages) == 2


def test_same_group_cross_household_users_only_receive_their_own(
    api_client: TestClient, admin_token: dict[str, str]
) -> None:
    """The Mealie "cross-household" case: two households sharing one group.

    Group-level recipe listings can span households, but the digest is a household-scoped
    summary and the send-time check runs against the recipient's own household.
    """
    user_a = register_digest_user(api_client, timezone="Asia/Shanghai")
    group_name = api_client.get(api_routes.groups_self, headers=user_a.token).json()["name"]
    user_b = create_same_group_household_user(api_client, admin_token, user_a.group_id, group_name)

    assert user_a.group_id == user_b.group_id
    assert user_a.household_id != user_b.household_id

    name_a = f"SameGroup-A {random_string(6)}"
    name_b = f"SameGroup-B {random_string(6)}"
    sender = RecordingSender()

    with freeze_time(datetime(2026, 12, 6, 12, 0, tzinfo=UTC)):
        relogin_under_freeze(api_client, user_a)
        relogin_under_freeze(api_client, user_b)
        create_recipe(api_client, user_a, name_a)
        create_recipe(api_client, user_b, name_b)

    results_a = run_household_digest(user_a, DIGEST_DATE, sender)
    results_b = run_household_digest(user_b, DIGEST_DATE, sender)
    assert [r.outcome for r in results_a] == ["sent"]
    assert [r.outcome for r in results_b] == ["sent"]

    mail_a = sender.for_recipient(user_a.email)
    mail_b = sender.for_recipient(user_b.email)
    assert len(mail_a) == 1 and len(mail_b) == 1
    assert name_a in mail_a[0].html
    assert name_b not in mail_a[0].html
    assert name_b in mail_b[0].html
    assert name_a not in mail_b[0].html


# --------------------------------------------------------------------------- #
# Date boundaries by recipient timezone
# --------------------------------------------------------------------------- #


def test_digest_date_boundaries_follow_recipient_timezone(api_client: TestClient) -> None:
    user = register_digest_user(api_client, timezone="Asia/Shanghai")
    late_name = f"Boundary Late {random_string(6)}"  # 23:59 CST on 12-06
    early_name = f"Boundary Early {random_string(6)}"  # 00:01 CST on 12-07

    with freeze_time(datetime(2026, 12, 6, 15, 59, tzinfo=UTC)) as freezer:
        relogin_under_freeze(api_client, user)
        late_slug = create_recipe(api_client, user, late_name)
        assert late_slug

        freezer.move_to(datetime(2026, 12, 6, 16, 1, tzinfo=UTC))  # 2026-12-07 00:01 CST
        create_recipe(api_client, user, early_name)

    sender = RecordingSender()

    day_a = run_household_digest(user, date(2026, 12, 6), sender)
    assert [r.outcome for r in day_a] == ["sent"]
    day_emails = sender.for_recipient(user.email)
    assert len(day_emails) == 1
    html_day_a = day_emails[0].html
    assert late_name in html_day_a
    assert early_name not in html_day_a

    day_b = run_household_digest(user, date(2026, 12, 7), sender)
    assert [r.outcome for r in day_b] == ["sent"]
    day_emails = sender.for_recipient(user.email)
    assert len(day_emails) == 2
    html_day_b = day_emails[1].html  # second email is the 12-07 digest
    assert early_name in html_day_b
    assert late_name not in html_day_b

    # One email per distinct date.
    assert len(sender.for_recipient(user.email)) == 2


def test_scheduled_sweep_sends_due_date_once_with_frozen_clock(api_client: TestClient) -> None:
    user = register_digest_user(api_client, timezone="Asia/Shanghai", send_time="08:00")
    recipe_name = f"Sweep Dinner {random_string(6)}"

    # Event happens at 18:00 CST on 12-06 (10:00 UTC).
    with freeze_time(datetime(2026, 12, 6, 10, 0, tzinfo=UTC)):
        relogin_under_freeze(api_client, user)
        create_recipe(api_client, user, recipe_name)

    sender = RecordingSender()
    sweep_now = datetime(2026, 12, 7, 0, 0, tzinfo=UTC)  # 08:00 CST on 12-07 -> D=12-06 due

    with session_context() as session:
        service = DailyDigestService(session, sender=sender)
        results = service.run_due(now=sweep_now)

    mine = [r for r in results if r.user_id == user.user_id]
    assert len(mine) == 1
    assert mine[0].outcome == "sent"
    assert mine[0].digest_date == DIGEST_DATE

    my_emails = sender.for_recipient(user.email)
    assert len(my_emails) == 1
    assert recipe_name in my_emails[0].html

    # The next minutely-style sweep at the same frozen instant is a no-op for this user.
    with session_context() as session:
        service = DailyDigestService(session, sender=sender)
        results_again = service.run_due(now=sweep_now)

    mine_again = [r for r in results_again if r.user_id == user.user_id]
    assert mine_again and mine_again[0].outcome == "already_sent"
    assert len(sender.for_recipient(user.email)) == 1


def test_due_digest_date_respects_send_time_and_timezone() -> None:
    from types import SimpleNamespace

    from mealie.services.digest.service import DailyDigestService

    class TzUser:
        def __init__(self, tz: str | None) -> None:
            self.timezone = tz

    pref = SimpleNamespace(daily_digest_time=dtime(8, 0))

    # Shanghai (UTC+8): 07:59 local is before the 08:00 slot -> latest recap is 12-05.
    before = datetime(2026, 12, 6, 23, 59, tzinfo=UTC)  # 2026-12-07 07:59 CST
    assert DailyDigestService.due_digest_date(TzUser("Asia/Shanghai"), pref.daily_digest_time, before) == date(
        2026, 12, 5
    )

    # 08:00 local exactly -> yesterday's (12-06) digest is due.
    at_slot = datetime(2026, 12, 7, 0, 0, tzinfo=UTC)  # 2026-12-07 08:00 CST
    assert DailyDigestService.due_digest_date(TzUser("Asia/Shanghai"), pref.daily_digest_time, at_slot) == DIGEST_DATE

    # UTC user at 00:00 is well before their 08:00 slot -> 12-05.
    assert DailyDigestService.due_digest_date(TzUser("UTC"), pref.daily_digest_time, at_slot) == date(2026, 12, 5)


# --------------------------------------------------------------------------- #
# Failure retry and idempotency
# --------------------------------------------------------------------------- #


def test_failed_send_is_retried_but_date_is_never_duplicated(api_client: TestClient) -> None:
    user = register_digest_user(api_client, timezone="UTC")
    recipe_name = f"Retry Stew {random_string(6)}"

    with freeze_time(datetime(2026, 12, 6, 12, 0, tzinfo=UTC)):
        relogin_under_freeze(api_client, user)
        create_recipe(api_client, user, recipe_name)

    # First transport attempt fails; the second succeeds.
    sender = RecordingSender(fail_times=1)

    with session_context() as session:
        service = DailyDigestService(session, sender=sender)

        first = service.send_for_user(user.user_id, DIGEST_DATE, now=datetime(2026, 12, 7, 8, 0, tzinfo=UTC))
        assert first.outcome == "failed"
        assert first.attempts == 1
        assert sender.messages == []

        second = service.send_for_user(user.user_id, DIGEST_DATE, now=datetime(2026, 12, 7, 8, 1, tzinfo=UTC))
        assert second.outcome == "sent"
        assert second.attempts == 2

        # A third attempt sees the sent ledger and does not touch the sender.
        third = service.send_for_user(user.user_id, DIGEST_DATE, now=datetime(2026, 12, 7, 8, 2, tzinfo=UTC))
        assert third.outcome == "already_sent"

    assert len(sender.messages) == 1
    assert len(sender.calls) == 2  # one failed SMTP attempt + one successful
    assert recipe_name in sender.messages[0].html

    records = digest_records(user.user_id)
    assert len(records) == 1
    assert records[0].status == "sent"
    assert records[0].attempts == 2
    assert records[0].sent_at is not None


def test_sender_exception_is_recorded_as_failure_and_retried(api_client: TestClient) -> None:
    user = register_digest_user(api_client, timezone="UTC")
    with freeze_time(datetime(2026, 12, 6, 12, 0, tzinfo=UTC)):
        relogin_under_freeze(api_client, user)
        create_recipe(api_client, user, f"Boom Stew {random_string(6)}")

    broken = RecordingSender(raise_error=True)
    with session_context() as session:
        service = DailyDigestService(session, sender=broken)
        result = service.send_for_user(user.user_id, DIGEST_DATE)
        assert result.outcome == "failed"
        assert result.error and "simulated SMTP outage" in result.error

    records = digest_records(user.user_id)
    assert len(records) == 1 and records[0].status == "failed" and records[0].error


# --------------------------------------------------------------------------- #
# Permission re-check at send time
# --------------------------------------------------------------------------- #


def test_send_time_permission_check_drops_objects_no_longer_visible(api_client: TestClient) -> None:
    user = register_digest_user(api_client, timezone="UTC")

    # A stale update event whose recipe no longer exists in the household must be filtered.
    stale_object_id = uuid4()
    with session_context() as session:
        session.add(
            DigestEventModel(
                session=session,
                group_id=user.group_id,
                household_id=user.household_id,
                event_id=str(uuid4()),
                event_type=EventTypes.recipe_updated.name,
                document_type="recipe",
                operation=EventOperation.update.value,
                object_type="recipe",
                object_key=f"recipe:{stale_object_id}",
                object_id=str(stale_object_id),
                object_name="Ghost Recipe",
                occurred_at=datetime(2026, 12, 6, 10, 0, tzinfo=UTC),
            )
        )
        session.commit()

    sender = RecordingSender()
    result = run_household_digest(user, DIGEST_DATE, sender)
    assert result[0].outcome == "empty"
    assert sender.messages == []

    records = digest_records(user.user_id)
    assert len(records) == 1 and records[0].status == "empty"


def test_delete_event_is_still_reported_after_object_is_gone(api_client: TestClient) -> None:
    user = register_digest_user(api_client, timezone="UTC")
    deleted_name = f"Deleted Family Recipe {random_string(6)}"

    # The delete event is the change itself; the object being absent at send time is expected.
    with session_context() as session:
        deleted_object_id = uuid4()
        session.add(
            DigestEventModel(
                session=session,
                group_id=user.group_id,
                household_id=user.household_id,
                event_id=str(uuid4()),
                event_type=EventTypes.recipe_deleted.name,
                document_type="recipe",
                operation=EventOperation.delete.value,
                object_type="recipe",
                object_key=f"recipe:{deleted_object_id}",
                object_id=str(deleted_object_id),
                object_name=deleted_name,
                object_slug="deleted-family-recipe",
                occurred_at=datetime(2026, 12, 6, 20, 0, tzinfo=UTC),
                actor_name=user.full_name,
            )
        )
        session.commit()

    sender = RecordingSender()
    results = run_household_digest(user, DIGEST_DATE, sender)
    assert results[0].outcome == "sent"
    assert len(sender.for_recipient(user.email)) == 1
    html = sender.messages[0].html
    assert deleted_name in html
    assert 'data-action="delete"' in html


# --------------------------------------------------------------------------- #
# Disabled households keep instant notifications
# --------------------------------------------------------------------------- #


def test_disabled_household_does_not_get_digest_but_event_log_and_bus_remain(
    api_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = register_digest_user(api_client, enabled=False)
    recipe_name = f"Instant Stew {random_string(6)}"

    with freeze_time(datetime(2026, 12, 6, 12, 0, tzinfo=UTC)):
        relogin_under_freeze(api_client, user)
        slug = create_recipe(api_client, user, recipe_name)
        patch_recipe_description(api_client, user, slug, "edit while digest off")

    # Events are still durably recorded (the recorder is independent of the config switch).
    assert count_digest_events(user.household_id) >= 2

    # The sweep only touches enabled households -> no digest email and no ledger rows.
    sender = RecordingSender()
    with session_context() as session:
        service = DailyDigestService(session, sender=sender)
        results = service.run_due(now=datetime(2026, 12, 7, 8, 0, tzinfo=UTC))

    # The sweep only touches enabled households -> the disabled household gets no result,
    # no email addressed to its member, and no ledger row. (The global sweep may retry
    # failures left by other tests in the shared database; those belong to other users.)
    assert [r for r in results if r.user_id == user.user_id] == []
    assert sender.for_recipient(user.email) == []
    assert digest_records(user.user_id) == []

    # The instant event-bus listener chain is untouched: a dispatch still fans out to listeners.
    published: list[Event] = []

    class SpyListener:
        def get_subscribers(self, event: Event) -> list[str]:
            return ["spy-destination"]

        def publish_to_subscribers(self, event: Event, subscribers: list[str]) -> None:
            published.append(event)

    monkeypatch.setattr(
        EventBusService,
        "_get_listeners",
        lambda self, group_id, household_id: [SpyListener()],
    )

    with session_context() as session:
        bus = EventBusService(session=session)
        bus.dispatch(
            integration_id="test",
            group_id=user.group_id,
            household_id=user.household_id,
            event_type=EventTypes.recipe_updated,
            document_data=EventRecipeData(
                operation=EventOperation.update,
                recipe_slug=slug,
                recipe_name=recipe_name,
            ),
            message="instant",
        )

    assert len(published) == 1
    assert published[0].event_type is EventTypes.recipe_updated
    assert isinstance(published[0].message, EventBusMessage)


# --------------------------------------------------------------------------- #
# Configuration API
# --------------------------------------------------------------------------- #


def test_digest_config_api_round_trip_and_permission(
    api_client: TestClient, unique_user: utils.TestUser, unprivileged_user: utils.TestUser
) -> None:
    # The household owner (self-registered user with household-manage permission) can read/write.
    response = api_client.get("/api/households/digest/config", headers=unique_user.token)
    assert response.status_code == 200
    assert response.json()["dailyDigestEnabled"] is False
    assert response.json()["dailyDigestTime"] == "08:00:00"

    response = api_client.put(
        "/api/households/digest/config",
        json={"dailyDigestEnabled": True, "dailyDigestTime": "21:30"},
        headers=unique_user.token,
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["dailyDigestEnabled"] is True
    assert body["dailyDigestTime"] == "21:30:00"
    assert body["householdId"] == unique_user.household_id

    # Persisted on the preferences row (its primary key is ``id``; ``household_id`` is a column).
    with session_context() as session:
        prefs = session.execute(
            select(HouseholdPreferencesModel).where(
                HouseholdPreferencesModel.household_id == UUID(unique_user.household_id)
            )
        ).scalar_one()
        assert prefs.daily_digest_enabled is True
        assert str(prefs.daily_digest_time) == "21:30:00"

    # A household member without manage permission is forbidden from changing config.
    forbidden = api_client.put(
        "/api/households/digest/config",
        json={"dailyDigestEnabled": False, "dailyDigestTime": "09:00"},
        headers=unprivileged_user.token,
    )
    assert forbidden.status_code == 403

    # Any member can still read the config.
    read_as_member = api_client.get("/api/households/digest/config", headers=unprivileged_user.token)
    assert read_as_member.status_code == 200
    assert read_as_member.json()["dailyDigestEnabled"] is True


def test_user_timezone_schema_rejects_unknown_zone() -> None:
    from pydantic import ValidationError

    from mealie.schema.user.user import UserBase

    with pytest.raises(ValidationError):
        UserBase(email="tz@example.com", timezone="Not/ARealZone")

    user = UserBase(email="tz@example.com", timezone=" Asia/Shanghai ")
    assert user.timezone == "Asia/Shanghai"
    assert UserBase(email="tz@example.com", timezone="").timezone is None
