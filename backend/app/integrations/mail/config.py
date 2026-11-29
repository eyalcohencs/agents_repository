"""Module-scoped SMTP settings for localized batch notification emails (T-014, AC-45, AC-111)."""

from __future__ import annotations

import math
from functools import lru_cache

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def _reject_header_injection(field_name: str, value: str) -> str:
    cleaned = value.strip()
    if any(ord(ch) <= 0x1F or ord(ch) == 0x7F for ch in cleaned):
        raise ValueError(f"{field_name} must not contain control or newline characters.")
    return cleaned


class MailSettings(BaseSettings):
    """SMTP delivery configuration loaded from environment variables."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    smtp_host: str = "localhost"
    smtp_port: int = Field(default=587, ge=1, le=65535)
    smtp_username: str | None = None
    smtp_password: str | None = None
    smtp_from_email: str = "noreply@ontrack.local"
    smtp_use_tls: bool = True
    smtp_use_ssl: bool = False
    smtp_timeout_s: float = Field(default=15.0, gt=0.0, le=300.0)

    @field_validator("smtp_port", "smtp_timeout_s", mode="before")
    @classmethod
    def _reject_bool_numeric(cls, value: object) -> object:
        if isinstance(value, bool):
            raise ValueError("Boolean values are not allowed for numeric SMTP settings.")
        return value

    @field_validator("smtp_timeout_s", mode="after")
    @classmethod
    def _validate_timeout(cls, value: float) -> float:
        if not math.isfinite(value) or value <= 0.0:
            raise ValueError("SMTP_TIMEOUT_S must be finite and greater than 0.")
        return value

    @field_validator("smtp_host", mode="after")
    @classmethod
    def _validate_host(cls, value: str) -> str:
        cleaned = _reject_header_injection("SMTP_HOST", value)
        if not cleaned or any(ch.isspace() for ch in cleaned):
            raise ValueError("SMTP_HOST must be a non-empty hostname without whitespace.")
        return cleaned

    @field_validator("smtp_from_email", mode="after")
    @classmethod
    def _validate_from_email(cls, value: str) -> str:
        cleaned = _reject_header_injection("SMTP_FROM_EMAIL", value)
        local, sep, domain = cleaned.partition("@")
        if not sep or not local or not domain or any(ch.isspace() for ch in cleaned):
            raise ValueError("SMTP_FROM_EMAIL must be a valid email address.")
        return cleaned

    @model_validator(mode="after")
    def _validate_tls_ssl(self) -> MailSettings:
        if self.smtp_use_tls and self.smtp_use_ssl:
            raise ValueError("SMTP_USE_TLS and SMTP_USE_SSL cannot both be True.")
        if self.smtp_username is not None:
            self.smtp_username = self.smtp_username.strip() or None
        return self


@lru_cache(maxsize=1)
def get_mail_settings() -> MailSettings:
    """Return cached SMTP mail settings."""
    return MailSettings()


__all__ = [
    "MailSettings",
    "get_mail_settings",
]
