"""Community contribution level derivation and ACTIVE-only upload counter (FR-024, AC-100..103)."""

from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.contracts.common import (
    ContributionLevelInfo,
    UploadStatus,
    derive_contribution_level,
)
from app.core.models import Upload

# Backwards-compatible alias matching T-010 task spec wording.
ContributionLevelSchema = ContributionLevelInfo


def count_active_uploads(db: Session, user_id: int) -> int:
    """Count strictly ``ACTIVE`` uploads for a user (never provisional/rejected/draft)."""
    stmt = (
        select(func.count())
        .select_from(Upload)
        .where(
            Upload.user_id == user_id,
            Upload.status == UploadStatus.ACTIVE.value,
        )
    )
    return int(db.execute(stmt).scalar_one())


def get_user_contribution_level(db: Session, user_id: int) -> ContributionLevelInfo:
    """Compute a user's derived community contribution level strictly from ``ACTIVE`` uploads."""
    active_count = count_active_uploads(db, user_id)
    return derive_contribution_level(active_count)


__all__ = [
    "ContributionLevelInfo",
    "ContributionLevelSchema",
    "count_active_uploads",
    "derive_contribution_level",
    "get_user_contribution_level",
]
