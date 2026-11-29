"""Mail sender protocol, stdlib SMTP adapter, and thread-safe test fake (T-014, AC-45, AC-89)."""

from __future__ import annotations

import logging
import smtplib
import threading
from dataclasses import dataclass
from email.message import EmailMessage
from typing import Protocol, runtime_checkable

from app.contracts.common import PreferredLanguage
from app.integrations.mail.config import MailSettings, get_mail_settings

logger = logging.getLogger(__name__)


class MailDeliveryError(RuntimeError):
    """Raised when an SMTP or mail transport attempt fails."""


@dataclass(frozen=True, slots=True)
class EmailPayload:
    """Self-contained bilingual email ready for SMTP or in-memory delivery."""

    to_email: str
    subject: str
    text_body: str
    html_body: str
    language: PreferredLanguage
    from_email: str | None = None


@runtime_checkable
class MailSender(Protocol):
    """Injectable protocol for sending notification emails."""

    def send(self, payload: EmailPayload) -> None:
        """Deliver an email payload or raise ``MailDeliveryError`` on transport failure."""
        ...


def _validate_header_value(name: str, value: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"Email {name} must not be empty.")
    if any(ord(ch) <= 0x1F or ord(ch) == 0x7F for ch in cleaned):
        raise ValueError(f"Email {name} must not contain control or newline characters.")
    return cleaned


def build_email_message(payload: EmailPayload, *, default_from: str) -> EmailMessage:
    """Build a multipart/alternative RFC 5322 ``EmailMessage`` with header-injection guards."""
    from_addr = _validate_header_value("from_email", payload.from_email or default_from)
    to_addr = _validate_header_value("to_email", payload.to_email)
    subject = _validate_header_value("subject", payload.subject)

    msg = EmailMessage()
    msg["From"] = from_addr
    msg["To"] = to_addr
    msg["Subject"] = subject
    msg.set_content(payload.text_body, subtype="plain", charset="utf-8")
    msg.add_alternative(payload.html_body, subtype="html", charset="utf-8")
    msg["Content-Language"] = payload.language
    return msg


class SmtpMailSender:
    """Production ``MailSender`` delivering multipart HTML+text emails via stdlib ``smtplib``."""

    def __init__(self, settings: MailSettings | None = None) -> None:
        self._settings = settings or get_mail_settings()

    @property
    def settings(self) -> MailSettings:
        """Return the active ``MailSettings``."""
        return self._settings

    def send(self, payload: EmailPayload) -> None:
        """Send ``payload`` via SMTP, wrapping transport failures in ``MailDeliveryError``."""
        message = build_email_message(payload, default_from=self._settings.smtp_from_email)
        try:
            if self._settings.smtp_use_ssl:
                with smtplib.SMTP_SSL(
                    host=self._settings.smtp_host,
                    port=self._settings.smtp_port,
                    timeout=self._settings.smtp_timeout_s,
                ) as smtp:
                    self._authenticate_and_send(smtp, message)
            else:
                with smtplib.SMTP(
                    host=self._settings.smtp_host,
                    port=self._settings.smtp_port,
                    timeout=self._settings.smtp_timeout_s,
                ) as smtp:
                    if self._settings.smtp_use_tls:
                        smtp.starttls()
                    self._authenticate_and_send(smtp, message)
        except (smtplib.SMTPException, OSError) as exc:
            logger.warning(
                "SMTP delivery failed host=%s port=%d error=%s",
                self._settings.smtp_host,
                self._settings.smtp_port,
                type(exc).__name__,
            )
            raise MailDeliveryError("Failed to deliver notification email via SMTP.") from exc

    def _authenticate_and_send(self, smtp: smtplib.SMTP, message: EmailMessage) -> None:
        if self._settings.smtp_username is not None:
            smtp.login(self._settings.smtp_username, self._settings.smtp_password or "")
        smtp.send_message(message)


class InMemoryMailSender:
    """Thread-safe in-memory ``MailSender`` fake with fault injection for deterministic tests."""

    def __init__(self, *, default_from: str = "noreply@ontrack.local") -> None:
        self._default_from = default_from
        self._lock = threading.Lock()
        self._sent_payloads: list[EmailPayload] = []
        self._sent_messages: list[EmailMessage] = []
        self.fail_next_count: int = 0
        self.fail_with: Exception | None = None

    @property
    def sent_payloads(self) -> list[EmailPayload]:
        """Return a snapshot copy of all delivered ``EmailPayload`` records."""
        with self._lock:
            return list(self._sent_payloads)

    @property
    def sent_messages(self) -> list[EmailMessage]:
        """Return a snapshot copy of all delivered RFC 5322 ``EmailMessage`` objects."""
        with self._lock:
            return list(self._sent_messages)

    def clear(self) -> None:
        """Reset recorded messages and fault-injection state."""
        with self._lock:
            self._sent_payloads.clear()
            self._sent_messages.clear()
            self.fail_next_count = 0
            self.fail_with = None

    def send(self, payload: EmailPayload) -> None:
        """Record ``payload`` or raise an injected transient ``MailDeliveryError``."""
        with self._lock:
            if self.fail_with is not None:
                raise self.fail_with
            if self.fail_next_count > 0:
                self.fail_next_count -= 1
                raise MailDeliveryError("Simulated transient SMTP delivery failure.")

            message = build_email_message(payload, default_from=self._default_from)
            self._sent_payloads.append(payload)
            self._sent_messages.append(message)


def create_mail_sender(settings: MailSettings | None = None) -> MailSender:
    """Construct the configured production ``MailSender``."""
    return SmtpMailSender(settings=settings or get_mail_settings())


__all__ = [
    "EmailPayload",
    "InMemoryMailSender",
    "MailDeliveryError",
    "MailSender",
    "SmtpMailSender",
    "build_email_message",
    "create_mail_sender",
]
