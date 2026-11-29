"""Route entitlement, rejection grace, and free-allowance state machine package (T-015)."""

from __future__ import annotations

from app.eligibility.config import EligibilitySettings, get_eligibility_settings
from app.eligibility.router import router
from app.eligibility.service import (
    EntitlementConfigValues,
    RouteEntitlementService,
    apply_rejection_grace_in_session,
    compute_coord_fingerprint,
    count_qualifying_uploads,
    decision_to_entitlement_response,
    evaluate_entitlement,
    load_entitlement_config,
    release_free_allowance_in_session,
    reserve_free_allowance_in_session,
    settle_free_allowance_in_session,
    verify_live_session_in_session,
)

__all__ = [
    "EligibilitySettings",
    "EntitlementConfigValues",
    "RouteEntitlementService",
    "apply_rejection_grace_in_session",
    "compute_coord_fingerprint",
    "count_qualifying_uploads",
    "decision_to_entitlement_response",
    "evaluate_entitlement",
    "get_eligibility_settings",
    "load_entitlement_config",
    "release_free_allowance_in_session",
    "reserve_free_allowance_in_session",
    "router",
    "settle_free_allowance_in_session",
    "verify_live_session_in_session",
]
