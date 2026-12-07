"""Household-facing configuration and manual trigger for the daily digest."""

from datetime import UTC, date, datetime
from functools import cached_property

from fastapi import HTTPException, status

from mealie.db.models.household.preferences import DEFAULT_DIGEST_SEND_TIME
from mealie.routes._base.base_controllers import BaseUserController
from mealie.routes._base.controller import controller
from mealie.routes._base.permissions import Perm, require
from mealie.routes._base.routers import UserAPIRouter
from mealie.schema.household.digest import (
    DigestConfigOut,
    DigestConfigUpdate,
    DigestSendRequest,
    DigestSendResponse,
    DigestSendResultOut,
)
from mealie.services.digest.service import DailyDigestService

router = UserAPIRouter(prefix="/households/digest", tags=["Households: Daily Digest"])


@controller(router)
class DailyDigestController(BaseUserController):
    @cached_property
    def digest_service(self) -> DailyDigestService:
        return DailyDigestService(self.session)

    @router.get("/config", response_model=DigestConfigOut)
    def get_digest_config(self) -> DigestConfigOut:
        """Returns the household's daily digest configuration."""
        preferences = self.repos.household_preferences.get_one(self.household_id)
        if preferences is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Household preferences not found")
        return DigestConfigOut(
            household_id=self.household_id,
            daily_digest_enabled=preferences.daily_digest_enabled,
            daily_digest_time=preferences.daily_digest_time or DEFAULT_DIGEST_SEND_TIME,
        )

    @router.put("/config", response_model=DigestConfigOut, dependencies=[require(Perm.HOUSEHOLD_MANAGE)])
    def update_digest_config(self, config: DigestConfigUpdate) -> DigestConfigOut:
        """Enables/disables the daily digest and sets the local send time."""
        self.repos.household_preferences.update(self.household_id, config.model_dump())
        return DigestConfigOut(
            household_id=self.household_id,
            daily_digest_enabled=config.daily_digest_enabled,
            daily_digest_time=config.daily_digest_time or DEFAULT_DIGEST_SEND_TIME,
        )

    @router.post("/send", response_model=DigestSendResponse, dependencies=[require(Perm.HOUSEHOLD_MANAGE)])
    def send_digest_now(self, payload: DigestSendRequest | None = None) -> DigestSendResponse:
        """Manually sends (or retries) digests for the household.

        With no ``digestDate`` the service sends the currently due date per recipient
        timezone and retries recent failures. Delivery is idempotent per user/date, so
        calling this repeatedly never duplicates an already-sent digest.
        """
        digest_date = payload.digest_date if payload is not None else None
        results = self.digest_service.send_for_household(self.household_id, digest_date)

        if digest_date is not None:
            target_date: date = digest_date
        elif results:
            target_date = results[0].digest_date
        else:
            target_date = datetime.now(UTC).date()

        return DigestSendResponse(
            digest_date=target_date,
            results=[
                DigestSendResultOut(
                    user_id=result.user_id,
                    digest_date=result.digest_date,
                    outcome=result.outcome,  # type: ignore[arg-type]
                    email_to=result.email_to,
                    item_count=result.item_count,
                    event_count=result.event_count,
                    attempts=result.attempts,
                    error=result.error,
                )
                for result in results
            ],
        )
