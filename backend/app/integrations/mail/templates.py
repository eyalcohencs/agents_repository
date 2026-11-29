"""Bilingual (`he` RTL / `en` LTR) batch-import notification email templates (AC-45, AC-111)."""

from __future__ import annotations

import html
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from app.contracts.common import (
    DEFAULT_PREFERRED_LANGUAGE,
    BatchImportSource,
    BatchImportStatus,
    PreferredLanguage,
)


@dataclass(frozen=True, slots=True)
class BatchImportEmailContext:
    """Structured data rendered into a batch import completion or failure email."""

    batch_id: UUID
    source: BatchImportSource
    status: BatchImportStatus
    total_files: int
    imported_count: int
    skipped_count: int
    failed_count: int
    started_at: datetime
    finished_at: datetime | None
    duration_seconds: float
    failure_reason: str | None = None
    recipient_name: str | None = None


@dataclass(frozen=True, slots=True)
class RenderedEmail:
    """Rendered bilingual email payload containing subject, plain-text, and HTML bodies."""

    subject: str
    text_body: str
    html_body: str
    language: PreferredLanguage


def normalize_language(language: str | None) -> PreferredLanguage:
    """Normalize a user language preference to a supported ``PreferredLanguage``."""
    if language == "en":
        return "en"
    if language == "he":
        return "he"
    return DEFAULT_PREFERRED_LANGUAGE


def _format_duration(duration_seconds: float, language: PreferredLanguage) -> str:
    safe_seconds = max(0.0, duration_seconds)
    if safe_seconds < 60.0:
        if language == "he":
            return f"{safe_seconds:.1f} שניות"
        return f"{safe_seconds:.1f}s"
    total_whole = int(round(safe_seconds))
    minutes, seconds = divmod(total_whole, 60)
    hours, minutes = divmod(minutes, 60)
    if language == "he":
        if hours > 0:
            return f"{hours} שעות, {minutes} דקות ו-{seconds} שניות"
        return f"{minutes} דקות ו-{seconds} שניות"
    if hours > 0:
        return f"{hours}h {minutes}m {seconds}s"
    return f"{minutes}m {seconds}s"


def _source_label(source: BatchImportSource, language: PreferredLanguage) -> str:
    if language == "he":
        return "אחסון ענן (S3)" if source == "cloud" else "תיקיית שרת מקומית"
    return "Cloud storage (S3)" if source == "cloud" else "Server local directory"


def _status_metadata(
    status: BatchImportStatus,
    language: PreferredLanguage,
) -> tuple[str, str, str]:
    """Return ``(subject_prefix, heading, status_label)`` for the given batch status."""
    if language == "he":
        if status == BatchImportStatus.COMPLETED:
            return (
                "OnTrack — ייבוא מסלולים אצווה הושלם בהצלחה",
                "ייבוא מסלולים אצווה הושלם",
                "הושלם בהצלחה",
            )
        if status == BatchImportStatus.COMPLETED_WITH_ERRORS:
            return (
                "OnTrack — ייבוא מסלולים אצווה הושלם עם שגיאות",
                "ייבוא מסלולים אצווה הושלם עם שגיאות חלקיות",
                "הושלם עם שגיאות",
            )
        return (
            "OnTrack — ייבוא מסלולים אצווה נכשל",
            "ייבוא מסלולים אצווה נכשל",
            "נכשל",
        )

    if status == BatchImportStatus.COMPLETED:
        return (
            "OnTrack — Batch Track Import Completed",
            "Batch Track Import Completed",
            "Completed",
        )
    if status == BatchImportStatus.COMPLETED_WITH_ERRORS:
        return (
            "OnTrack — Batch Track Import Completed with Errors",
            "Batch Track Import Completed with Errors",
            "Completed with errors",
        )
    return (
        "OnTrack — Batch Track Import Failed",
        "Batch Track Import Failed",
        "Failed",
    )


def _default_failure_reason(context: BatchImportEmailContext, language: PreferredLanguage) -> str:
    if context.failure_reason:
        return context.failure_reason
    if context.total_files == 0:
        if language == "he":
            return "סריקת מקור הקבצים נכשלה לפני התחלת עיבוד המסלולים."
        return "Scanning the track source failed before file processing could begin."
    if language == "he":
        return "כל קבצי המסלולים באצווה נכשלו בעיבוד."
    return "All track files in the batch failed during processing."


def render_batch_import_email(
    context: BatchImportEmailContext,
    *,
    language: str | None = DEFAULT_PREFERRED_LANGUAGE,
) -> RenderedEmail:
    """Render a localized HTML (RTL/LTR) and plain-text batch summary/failure email."""
    lang = normalize_language(language)
    direction = "rtl" if lang == "he" else "ltr"
    text_align = "right" if lang == "he" else "left"

    subject_prefix, heading, status_label = _status_metadata(context.status, lang)
    short_batch_id = str(context.batch_id)
    subject = f"{subject_prefix} ({short_batch_id[:8]})"
    source_text = _source_label(context.source, lang)
    duration_text = _format_duration(context.duration_seconds, lang)
    is_failure = context.status == BatchImportStatus.FAILED
    failure_note = _default_failure_reason(context, lang) if is_failure else None

    greeting_name = (context.recipient_name or "").strip()

    if lang == "he":
        greeting = f"שלום {greeting_name}," if greeting_name else "שלום,"
        intro = (
            "תהליך ייבוא המסלולים באצווה נכשל. להלן פרטי הריצה:"
            if is_failure
            else "תהליך ייבוא המסלולים באצווה הסתיים. להלן סיכום התוצאות:"
        )
        labels = {
            "batch_id": "מזהה אצווה",
            "source": "מקור",
            "status": "סטטוס",
            "total": "סה\"כ קבצים",
            "imported": "מסלולים שיובאו",
            "skipped": "קבצים שדולגו",
            "failed": "קבצים שנכשלו",
            "duration": "זמן עיבוד",
            "failure_reason": "סיבת כשל",
            "footer": "הודעה זו נשלחה אוטומטית ממערכת OnTrack.",
        }
    else:
        greeting = f"Hello {greeting_name}," if greeting_name else "Hello,"
        intro = (
            "The administrator batch track import failed. Run details are below:"
            if is_failure
            else "The administrator batch track import has finished. Summary details are below:"
        )
        labels = {
            "batch_id": "Batch ID",
            "source": "Source",
            "status": "Status",
            "total": "Total files",
            "imported": "Imported tracks",
            "skipped": "Skipped files",
            "failed": "Failed files",
            "duration": "Processing time",
            "failure_reason": "Failure reason",
            "footer": "This notification was sent automatically by OnTrack.",
        }

    text_lines = [
        greeting,
        "",
        intro,
        "",
        f"{labels['batch_id']}: {short_batch_id}",
        f"{labels['source']}: {source_text}",
        f"{labels['status']}: {status_label}",
        f"{labels['total']}: {context.total_files}",
        f"{labels['imported']}: {context.imported_count}",
        f"{labels['skipped']}: {context.skipped_count}",
        f"{labels['failed']}: {context.failed_count}",
        f"{labels['duration']}: {duration_text}",
    ]
    if failure_note is not None:
        text_lines.append(f"{labels['failure_reason']}: {failure_note}")
    text_lines.extend(["", labels["footer"]])
    text_body = "\n".join(text_lines)

    rows = [
        (labels["batch_id"], short_batch_id),
        (labels["source"], source_text),
        (labels["status"], status_label),
        (labels["total"], str(context.total_files)),
        (labels["imported"], str(context.imported_count)),
        (labels["skipped"], str(context.skipped_count)),
        (labels["failed"], str(context.failed_count)),
        (labels["duration"], duration_text),
    ]
    if failure_note is not None:
        rows.append((labels["failure_reason"], failure_note))

    table_rows_html = "\n".join(
        (
            "<tr>"
            f'<th style="padding:8px 12px;border-bottom:1px solid #e2e8f0;text-align:{text_align};'
            f'font-weight:600;color:#334155;">{html.escape(label)}</th>'
            f'<td style="padding:8px 12px;border-bottom:1px solid #e2e8f0;text-align:{text_align};'
            f'color:#0f172a;">{html.escape(val)}</td>'
            "</tr>"
        )
        for label, val in rows
    )

    accent_color = "#b91c1c" if is_failure else "#15803d"
    html_body = (
        f'<!DOCTYPE html>\n<html lang="{lang}" dir="{direction}">\n'
        '<head><meta charset="utf-8" />'
        f"<title>{html.escape(subject)}</title></head>\n"
        f'<body dir="{direction}" style="font-family:Arial,Helvetica,sans-serif;'
        f'direction:{direction};text-align:{text_align};color:#0f172a;margin:0;padding:24px;'
        'background-color:#f8fafc;">\n'
        '<div style="max-width:600px;margin:0 auto;background:#ffffff;border:1px solid #e2e8f0;'
        'border-radius:8px;padding:24px;">\n'
        f'<h1 style="margin:0 0 12px 0;font-size:20px;color:{accent_color};">'
        f"{html.escape(heading)}</h1>\n"
        f'<p style="margin:0 0 12px 0;">{html.escape(greeting)}</p>\n'
        f'<p style="margin:0 0 16px 0;">{html.escape(intro)}</p>\n'
        '<table style="width:100%;border-collapse:collapse;margin-bottom:16px;">\n'
        f"{table_rows_html}\n"
        "</table>\n"
        f'<p style="margin:16px 0 0 0;font-size:12px;color:#64748b;">'
        f"{html.escape(labels['footer'])}</p>\n"
        "</div>\n</body>\n</html>"
    )

    return RenderedEmail(
        subject=subject,
        text_body=text_body,
        html_body=html_body,
        language=lang,
    )


__all__ = [
    "BatchImportEmailContext",
    "RenderedEmail",
    "normalize_language",
    "render_batch_import_email",
]
