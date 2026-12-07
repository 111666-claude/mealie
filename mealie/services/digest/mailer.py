"""Renders and sends the daily digest email.

The transport is injected as a ``DigestSender`` so tests can capture messages with an
in-memory sender while production uses the SMTP-backed :class:`EmailService`.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from jinja2 import Template

from mealie.core.config import get_app_settings
from mealie.lang.providers import get_locale_provider
from mealie.services.email.email_service import EmailService

if TYPE_CHECKING:
    from mealie.services.digest.service import DigestContent, DigestItem

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "email" / "templates"


class DigestSender(Protocol):
    def send(self, email_to: str, subject: str, html: str) -> bool: ...


class EmailServiceDigestSender:
    """Default sender: delegates to the configured SMTP EmailService."""

    def __init__(self, email_service: EmailService | None = None) -> None:
        self.email_service = email_service or EmailService()

    def send(self, email_to: str, subject: str, html: str) -> bool:
        return self.email_service.send_digest_email(email_to, subject, html)


class DigestMailer:
    def __init__(self, sender: DigestSender | None = None, locale: str | None = None) -> None:
        self.sender: DigestSender = sender or EmailServiceDigestSender()
        self.translator = get_locale_provider(locale)
        self._template = Template((TEMPLATES_DIR / "daily_digest.html").read_text(encoding="utf-8"), autoescape=True)
        self.settings = get_app_settings()

    def _action_label(self, action: str) -> str:
        fallback = {"create": "Created", "update": "Updated", "delete": "Deleted"}.get(action, action.title())
        return self.translator.t(f"emails.digest.action-{action}", default=fallback)

    def _item_meta(self, item: DigestItem, timezone_name: str) -> str:
        parts: list[str] = []
        if item.update_count > 0:
            if item.operations and item.operations[0] == "create":
                parts.append(
                    self.translator.t(
                        "emails.digest.created-and-updated",
                        default=f"Created and edited {item.update_count} times",
                        count=item.update_count,
                    )
                )
            elif item.update_count == 1:
                parts.append(self.translator.t("emails.digest.edit-once", default="Edited once"))
            else:
                parts.append(
                    self.translator.t(
                        "emails.digest.edit-many",
                        default=f"Edited {item.update_count} times",
                        count=item.update_count,
                    )
                )

        if item.last_actor_name:
            parts.append(
                self.translator.t(
                    "emails.digest.by-actor",
                    default=f"by {item.last_actor_name}",
                    actor=item.last_actor_name,
                )
            )

        if item.last_at is not None:
            from zoneinfo import ZoneInfo

            try:
                local_time = item.last_at.astimezone(ZoneInfo(timezone_name))
                time_label = local_time.strftime("%H:%M")
                parts.append(
                    self.translator.t(
                        "emails.digest.last-change",
                        default=f"Last change at {time_label}",
                        time=time_label,
                    )
                )
            except Exception:
                pass

        return " · ".join(parts)

    def render_subject(self, content: DigestContent) -> str:
        return self.translator.t(
            "emails.digest.subject",
            default=f"Mealie Daily Digest - {content.digest_date.isoformat()}",
            date=content.digest_date.isoformat(),
        )

    def render_html(self, content: DigestContent) -> str:
        date_label = content.digest_date.isoformat()
        items_view = []
        for item in content.items:
            detail = item.detail
            if item.object_type == "mealplan" and detail:
                detail = self.translator.t(
                    "emails.digest.mealplan-date",
                    default=f"Meal plan for {detail}",
                    date=detail,
                )
            items_view.append(
                {
                    "data_key": item.object_key,
                    "object_type": item.object_type,
                    "action": item.action,
                    "action_label": self._action_label(item.action),
                    "title": item.title,
                    "url": item.url,
                    "detail": detail,
                    "meta": self._item_meta(item, content.timezone_name),
                    "event_count": item.event_count,
                    "update_count": item.update_count,
                }
            )

        return self._template.render(
            subject=self.render_subject(content),
            header_text=self.translator.t("emails.digest.header_text", default="Daily Digest"),
            date_label=date_label,
            household_name=content.household_name,
            intro=self.translator.t(
                "emails.digest.intro",
                default=f"Here is the activity in {content.household_name} for {date_label}.",
                household=content.household_name,
                date=date_label,
            ),
            items=items_view,
            button_link=self.settings.BASE_URL,
            button_text=self.translator.t("emails.digest.view-recipes", default="Open Mealie"),
            footer=self.translator.t(
                "emails.digest.footer",
                default=(
                    f"You are receiving this daily summary because the {content.household_name} "
                    "household enabled daily digests in Mealie."
                ),
                household=content.household_name,
            ),
        )

    def send(self, content: DigestContent) -> bool:
        subject = self.render_subject(content)
        html = self.render_html(content)
        return self.sender.send(content.recipient_email, subject, html)
