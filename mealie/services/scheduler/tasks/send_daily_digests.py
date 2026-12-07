"""Scheduled entry point for the household daily digest sweep.

Runs on the minutely tick; the service itself decides which household/recipient dates
are due based on each recipient's timezone and the household's configured send time, and
the send ledger makes delivery idempotent per user/date while retrying failures.
"""

from mealie.core.root_logger import get_logger
from mealie.db.db_setup import session_context
from mealie.services.digest.service import DailyDigestService

logger = get_logger()


def send_daily_digests() -> None:
    with session_context() as session:
        service = DailyDigestService(session)
        results = service.run_due()

    for result in results:
        if result.outcome == "failed":
            logger.error(
                "Daily digest delivery failed user=%s date=%s attempts=%d error=%s",
                result.user_id,
                result.digest_date,
                result.attempts,
                result.error,
            )
