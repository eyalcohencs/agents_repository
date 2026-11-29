"""Localized notification mail integration package (T-014, AC-45, AC-89, AC-111)."""

from __future__ import annotations

from app.integrations.mail.config import MailSettings, get_mail_settings
from app.integrations.mail.sender import (
    EmailPayload,
    InMemoryMailSender,
    MailDeliveryError,
    MailSender,
    SmtpMailSender,
    build_email_message,
    create_mail_sender,
)
from app.integrations.mail.templates import (
    BatchImportEmailContext,
    RenderedEmail,
    normalize_language,
    render_batch_import_email,
)

__all__ = [
    "BatchImportEmailContext",
    "EmailPayload",
    "InMemoryMailSender",
    "MailDeliveryError",
    "MailSender",
    "MailSettings",
    "RenderedEmail",
    "SmtpMailSender",
    "build_email_message",
    "create_mail_sender",
    "get_mail_settings",
    "normalize_language",
    "render_batch_import_email",
]
