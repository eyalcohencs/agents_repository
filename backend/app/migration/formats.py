"""Legacy password hash format classification and locked sentinel helpers (T-019)."""

from __future__ import annotations

import base64
import binascii
import re
import secrets
from dataclasses import dataclass, field
from enum import StrEnum

from argon2 import Type, extract_parameters
from argon2.exceptions import InvalidHashError

from app.auth.passwords import needs_rehash

LOCKED_SENTINEL_PREFIX = "!RESET_REQUIRED!"

_B64_UNPADDED_RE = re.compile(r"^[A-Za-z0-9+/]+$")
_AB64_RE = re.compile(r"^[A-Za-z0-9./]+$")
_HEX_RE = re.compile(r"^[0-9a-fA-F]+$")
_BCRYPT_RE = re.compile(r"^\$(2[aby])\$(\d{2})\$([./A-Za-z0-9]{53})$")
_WERKZEUG_PBKDF2_RE = re.compile(r"^pbkdf2:sha256(?::(\d+))?\$([^$]+)\$([0-9a-fA-F]+)$")
_DJANGO_PBKDF2_RE = re.compile(r"^pbkdf2_sha256\$(\d+)\$([^$]+)\$([A-Za-z0-9+/=]+)$")
_PASSLIB_PBKDF2_RE = re.compile(r"^\$pbkdf2-sha256\$(\d+)\$([A-Za-z0-9./]+)\$([A-Za-z0-9./]+)$")
_WERKZEUG_SCRYPT_RE = re.compile(r"^scrypt:(\d+):(\d+):(\d+)\$([^$]+)\$([0-9a-fA-F]+)$")
_MCF_SCRYPT_RE = re.compile(
    r"^\$scrypt\$ln=(\d+),r=(\d+),p=(\d+)\$([A-Za-z0-9+/=.]+)\$([A-Za-z0-9+/=.]+)$"
)
_WEAK_PREFIX_RE = re.compile(
    r"^(?:md5|sha1|sha256|sha512|plain|plaintext|unsalted_md5|unsalted_sha1)\$|"
    r"^\{(?:MD5|SHA|SHA1|SHA256|PLAIN)\}",
    re.IGNORECASE,
)


class HashCategory(StrEnum):
    """High-level security classification for legacy password hashes."""

    ARGON2ID_CURRENT = "argon2id_current"
    ARGON2_UPGRADEABLE = "argon2_upgradeable"
    LEGACY_PBKDF2_SHA256 = "legacy_pbkdf2_sha256"
    LEGACY_SCRYPT = "legacy_scrypt"
    LEGACY_BCRYPT = "legacy_bcrypt"
    INCOMPATIBLE = "incompatible"


NON_ARGON2_STRONG_CATEGORIES: frozenset[HashCategory] = frozenset(
    {
        HashCategory.LEGACY_PBKDF2_SHA256,
        HashCategory.LEGACY_SCRYPT,
        HashCategory.LEGACY_BCRYPT,
    }
)


@dataclass(frozen=True, slots=True)
class HashClassification:
    """Safe classification metadata for a legacy password hash (never stores raw hash)."""

    category: HashCategory
    detected_format: str
    compatible_with_current_auth: bool
    needs_rehash_on_login: bool
    is_strong_kdf: bool
    requires_reset_by_default: bool
    reason: str
    params: dict[str, int | str] = field(default_factory=dict)


def generate_locked_sentinel() -> str:
    """Return an unusable sentinel hash that fails constant-time Argon2id verification."""
    return f"{LOCKED_SENTINEL_PREFIX}{secrets.token_hex(16)}"


def is_locked_sentinel(password_hash: str | None) -> bool:
    """Return True if ``password_hash`` is a migration locked-reset sentinel."""
    return isinstance(password_hash, str) and password_hash.startswith(LOCKED_SENTINEL_PREFIX)


def _decode_unpadded_b64(token: str) -> bytes | None:
    """Decode standard PHC unpadded base64, returning None if malformed."""
    if not token or not _B64_UNPADDED_RE.fullmatch(token):
        return None
    padding = "=" * ((4 - len(token) % 4) % 4)
    try:
        return base64.b64decode(token + padding, validate=True)
    except (binascii.Error, ValueError):
        return None


def _decode_ab64(token: str) -> bytes | None:
    """Decode passlib adapted base64 (`.` replaces `+`, unpadded)."""
    if not token or not _AB64_RE.fullmatch(token):
        return None
    standard = token.replace(".", "+")
    return _decode_unpadded_b64(standard)


def _is_power_of_two(n: int) -> bool:
    return n >= 2 and (n & (n - 1)) == 0


def _classify_argon2(raw: str) -> HashClassification:
    """Validate and classify PHC-encoded Argon2 hashes."""
    parts = raw.split("$")
    # Valid PHC forms:
    # ['', 'argon2id', 'v=19', 'm=...,t=...,p=...', salt, hash] (6 parts)
    # ['', 'argon2id', 'm=...,t=...,p=...', salt, hash] (5 parts, legacy v=16)
    if len(parts) not in (5, 6) or parts[0] != "":
        return HashClassification(
            category=HashCategory.INCOMPATIBLE,
            detected_format="malformed_argon2",
            compatible_with_current_auth=False,
            needs_rehash_on_login=False,
            is_strong_kdf=False,
            requires_reset_by_default=True,
            reason="Malformed Argon2 PHC structure; support-assisted reset required.",
        )

    salt_bytes = _decode_unpadded_b64(parts[-2])
    hash_bytes = _decode_unpadded_b64(parts[-1])
    if (
        salt_bytes is None
        or hash_bytes is None
        or len(salt_bytes) < 8
        or len(hash_bytes) < 16
    ):
        return HashClassification(
            category=HashCategory.INCOMPATIBLE,
            detected_format="malformed_argon2",
            compatible_with_current_auth=False,
            needs_rehash_on_login=False,
            is_strong_kdf=False,
            requires_reset_by_default=True,
            reason="Malformed Argon2 salt or digest encoding; support-assisted reset required.",
        )

    try:
        params = extract_parameters(raw)
    except InvalidHashError:
        return HashClassification(
            category=HashCategory.INCOMPATIBLE,
            detected_format="malformed_argon2",
            compatible_with_current_auth=False,
            needs_rehash_on_login=False,
            is_strong_kdf=False,
            requires_reset_by_default=True,
            reason="Unparseable Argon2 parameters; support-assisted reset required.",
        )

    if (
        params.time_cost < 1
        or params.parallelism < 1
        or params.memory_cost < 8 * params.parallelism
    ):
        return HashClassification(
            category=HashCategory.INCOMPATIBLE,
            detected_format="malformed_argon2",
            compatible_with_current_auth=False,
            needs_rehash_on_login=False,
            is_strong_kdf=False,
            requires_reset_by_default=True,
            reason="Invalid Argon2 cost parameters; support-assisted reset required.",
        )

    variant_map = {
        Type.ID: "argon2id",
        Type.I: "argon2i",
        Type.D: "argon2d",
    }
    variant_name = variant_map.get(params.type, "argon2_unknown")
    safe_params: dict[str, int | str] = {
        "variant": variant_name,
        "version": params.version,
        "memory_cost": params.memory_cost,
        "time_cost": params.time_cost,
        "parallelism": params.parallelism,
        "salt_len": len(salt_bytes),
        "hash_len": len(hash_bytes),
    }

    if params.type == Type.ID and not needs_rehash(raw):
        return HashClassification(
            category=HashCategory.ARGON2ID_CURRENT,
            detected_format="argon2id_current",
            compatible_with_current_auth=True,
            needs_rehash_on_login=False,
            is_strong_kdf=True,
            requires_reset_by_default=False,
            reason="Matches current Argon2id parameters.",
            params=safe_params,
        )

    detected = "argon2id_weak_params" if params.type == Type.ID else variant_name
    return HashClassification(
        category=HashCategory.ARGON2_UPGRADEABLE,
        detected_format=detected,
        compatible_with_current_auth=True,
        needs_rehash_on_login=True,
        is_strong_kdf=True,
        requires_reset_by_default=False,
        reason=(
            f"Compatible {variant_name} hash; will be automatically rehashed to current "
            "Argon2id parameters on next login."
        ),
        params=safe_params,
    )


def _classify_pbkdf2(raw: str) -> HashClassification | None:
    """Classify Werkzeug, Django, or Passlib PBKDF2-SHA256 hashes."""
    werkzeug_match = _WERKZEUG_PBKDF2_RE.fullmatch(raw)
    if werkzeug_match is not None:
        iterations_str, _salt, digest_hex = werkzeug_match.groups()
        iterations = int(iterations_str) if iterations_str is not None else 260_000
        if iterations < 1 or len(digest_hex) != 64:
            return HashClassification(
                category=HashCategory.INCOMPATIBLE,
                detected_format="malformed_pbkdf2",
                compatible_with_current_auth=False,
                needs_rehash_on_login=False,
                is_strong_kdf=False,
                requires_reset_by_default=True,
                reason="Malformed Werkzeug PBKDF2-SHA256 hash; support-assisted reset required.",
            )
        return HashClassification(
            category=HashCategory.LEGACY_PBKDF2_SHA256,
            detected_format="werkzeug_pbkdf2_sha256",
            compatible_with_current_auth=False,
            needs_rehash_on_login=True,
            is_strong_kdf=True,
            requires_reset_by_default=True,
            reason=(
                "Strong legacy Werkzeug PBKDF2-SHA256 hash; requires support-assisted reset "
                "unless preserved with --preserve-non-argon2."
            ),
            params={"scheme": "werkzeug", "digest": "sha256", "iterations": iterations},
        )

    django_match = _DJANGO_PBKDF2_RE.fullmatch(raw)
    if django_match is not None:
        iterations_str, _salt, digest_b64 = django_match.groups()
        iterations = int(iterations_str)
        try:
            digest_bytes = base64.b64decode(digest_b64, validate=True)
        except (binascii.Error, ValueError):
            digest_bytes = b""
        if iterations < 1 or len(digest_bytes) != 32:
            return HashClassification(
                category=HashCategory.INCOMPATIBLE,
                detected_format="malformed_pbkdf2",
                compatible_with_current_auth=False,
                needs_rehash_on_login=False,
                is_strong_kdf=False,
                requires_reset_by_default=True,
                reason="Malformed Django PBKDF2-SHA256 hash; support-assisted reset required.",
            )
        return HashClassification(
            category=HashCategory.LEGACY_PBKDF2_SHA256,
            detected_format="django_pbkdf2_sha256",
            compatible_with_current_auth=False,
            needs_rehash_on_login=True,
            is_strong_kdf=True,
            requires_reset_by_default=True,
            reason=(
                "Strong legacy Django PBKDF2-SHA256 hash; requires support-assisted reset "
                "unless preserved with --preserve-non-argon2."
            ),
            params={"scheme": "django", "digest": "sha256", "iterations": iterations},
        )

    passlib_match = _PASSLIB_PBKDF2_RE.fullmatch(raw)
    if passlib_match is not None:
        rounds_str, salt_ab64, digest_ab64 = passlib_match.groups()
        rounds = int(rounds_str)
        salt_bytes = _decode_ab64(salt_ab64)
        passlib_digest = _decode_ab64(digest_ab64)
        if rounds < 1 or salt_bytes is None or passlib_digest is None or len(passlib_digest) != 32:
            return HashClassification(
                category=HashCategory.INCOMPATIBLE,
                detected_format="malformed_pbkdf2",
                compatible_with_current_auth=False,
                needs_rehash_on_login=False,
                is_strong_kdf=False,
                requires_reset_by_default=True,
                reason="Malformed Passlib PBKDF2-SHA256 hash; support-assisted reset required.",
            )
        return HashClassification(
            category=HashCategory.LEGACY_PBKDF2_SHA256,
            detected_format="passlib_pbkdf2_sha256",
            compatible_with_current_auth=False,
            needs_rehash_on_login=True,
            is_strong_kdf=True,
            requires_reset_by_default=True,
            reason=(
                "Strong legacy Passlib PBKDF2-SHA256 hash; requires support-assisted reset "
                "unless preserved with --preserve-non-argon2."
            ),
            params={"scheme": "passlib", "digest": "sha256", "iterations": rounds},
        )

    if raw.startswith(("pbkdf2:", "pbkdf2_", "$pbkdf2")):
        return HashClassification(
            category=HashCategory.INCOMPATIBLE,
            detected_format="malformed_pbkdf2",
            compatible_with_current_auth=False,
            needs_rehash_on_login=False,
            is_strong_kdf=False,
            requires_reset_by_default=True,
            reason="Unsupported or malformed PBKDF2 hash; support-assisted reset required.",
        )

    return None


def _classify_scrypt(raw: str) -> HashClassification | None:
    """Classify Werkzeug or MCF/Passlib scrypt hashes."""
    werkzeug_match = _WERKZEUG_SCRYPT_RE.fullmatch(raw)
    if werkzeug_match is not None:
        n_str, r_str, p_str, _salt, digest_hex = werkzeug_match.groups()
        n_val, r_val, p_val = int(n_str), int(r_str), int(p_str)
        if (
            not _is_power_of_two(n_val)
            or r_val < 1
            or p_val < 1
            or len(digest_hex) < 32
            or len(digest_hex) % 2 != 0
        ):
            return HashClassification(
                category=HashCategory.INCOMPATIBLE,
                detected_format="malformed_scrypt",
                compatible_with_current_auth=False,
                needs_rehash_on_login=False,
                is_strong_kdf=False,
                requires_reset_by_default=True,
                reason="Malformed Werkzeug scrypt hash; support-assisted reset required.",
            )
        return HashClassification(
            category=HashCategory.LEGACY_SCRYPT,
            detected_format="werkzeug_scrypt",
            compatible_with_current_auth=False,
            needs_rehash_on_login=True,
            is_strong_kdf=True,
            requires_reset_by_default=True,
            reason=(
                "Strong legacy Werkzeug scrypt hash; requires support-assisted reset "
                "unless preserved with --preserve-non-argon2."
            ),
            params={"scheme": "werkzeug", "n": n_val, "r": r_val, "p": p_val},
        )

    mcf_match = _MCF_SCRYPT_RE.fullmatch(raw)
    if mcf_match is not None:
        ln_str, r_str, p_str, salt_b64, digest_b64 = mcf_match.groups()
        ln_val, r_val, p_val = int(ln_str), int(r_str), int(p_str)
        salt_bytes = _decode_ab64(salt_b64) or _decode_unpadded_b64(salt_b64.rstrip("="))
        digest_bytes = _decode_ab64(digest_b64) or _decode_unpadded_b64(digest_b64.rstrip("="))
        if (
            ln_val < 1
            or ln_val > 30
            or r_val < 1
            or p_val < 1
            or salt_bytes is None
            or digest_bytes is None
            or len(digest_bytes) < 16
        ):
            return HashClassification(
                category=HashCategory.INCOMPATIBLE,
                detected_format="malformed_scrypt",
                compatible_with_current_auth=False,
                needs_rehash_on_login=False,
                is_strong_kdf=False,
                requires_reset_by_default=True,
                reason="Malformed MCF scrypt hash; support-assisted reset required.",
            )
        return HashClassification(
            category=HashCategory.LEGACY_SCRYPT,
            detected_format="scrypt_mcf",
            compatible_with_current_auth=False,
            needs_rehash_on_login=True,
            is_strong_kdf=True,
            requires_reset_by_default=True,
            reason=(
                "Strong legacy MCF scrypt hash; requires support-assisted reset "
                "unless preserved with --preserve-non-argon2."
            ),
            params={"scheme": "mcf", "n": 1 << ln_val, "ln": ln_val, "r": r_val, "p": p_val},
        )

    if raw.startswith(("scrypt:", "$scrypt$")):
        return HashClassification(
            category=HashCategory.INCOMPATIBLE,
            detected_format="malformed_scrypt",
            compatible_with_current_auth=False,
            needs_rehash_on_login=False,
            is_strong_kdf=False,
            requires_reset_by_default=True,
            reason="Unsupported or malformed scrypt hash; support-assisted reset required.",
        )

    return None


def _classify_bcrypt(raw: str) -> HashClassification | None:
    """Classify modular crypt bcrypt hashes ($2a$, $2b$, $2y$)."""
    match = _BCRYPT_RE.fullmatch(raw)
    if match is not None:
        variant, cost_str, _body = match.groups()
        cost = int(cost_str)
        if 4 <= cost <= 31:
            return HashClassification(
                category=HashCategory.LEGACY_BCRYPT,
                detected_format="bcrypt",
                compatible_with_current_auth=False,
                needs_rehash_on_login=True,
                is_strong_kdf=True,
                requires_reset_by_default=True,
                reason=(
                    "Strong legacy bcrypt hash; requires support-assisted reset "
                    "unless preserved with --preserve-non-argon2."
                ),
                params={"variant": variant, "cost": cost},
            )
        return HashClassification(
            category=HashCategory.INCOMPATIBLE,
            detected_format="malformed_bcrypt",
            compatible_with_current_auth=False,
            needs_rehash_on_login=False,
            is_strong_kdf=False,
            requires_reset_by_default=True,
            reason="Invalid bcrypt cost factor; support-assisted reset required.",
        )

    if raw.startswith(("$2a$", "$2b$", "$2y$", "$2$")):
        return HashClassification(
            category=HashCategory.INCOMPATIBLE,
            detected_format="malformed_bcrypt",
            compatible_with_current_auth=False,
            needs_rehash_on_login=False,
            is_strong_kdf=False,
            requires_reset_by_default=True,
            reason="Malformed bcrypt hash; support-assisted reset required.",
        )

    return None


def classify_password_hash(password_hash: str | None) -> HashClassification:
    """Classify a legacy password hash without leaking raw secrets in metadata."""
    if not isinstance(password_hash, str) or not password_hash.strip():
        return HashClassification(
            category=HashCategory.INCOMPATIBLE,
            detected_format="empty",
            compatible_with_current_auth=False,
            needs_rehash_on_login=False,
            is_strong_kdf=False,
            requires_reset_by_default=True,
            reason="Missing or empty password hash; support-assisted reset required.",
        )

    raw = password_hash.strip()

    if is_locked_sentinel(raw):
        return HashClassification(
            category=HashCategory.INCOMPATIBLE,
            detected_format="locked_sentinel",
            compatible_with_current_auth=False,
            needs_rehash_on_login=False,
            is_strong_kdf=False,
            requires_reset_by_default=True,
            reason="Account is locked pending support-assisted password reset.",
        )

    if raw.startswith(("$argon2id$", "$argon2i$", "$argon2d$")):
        return _classify_argon2(raw)

    pbkdf2_result = _classify_pbkdf2(raw)
    if pbkdf2_result is not None:
        return pbkdf2_result

    scrypt_result = _classify_scrypt(raw)
    if scrypt_result is not None:
        return scrypt_result

    bcrypt_result = _classify_bcrypt(raw)
    if bcrypt_result is not None:
        return bcrypt_result

    if _HEX_RE.fullmatch(raw):
        hex_len = len(raw)
        hex_formats = {
            32: ("md5_hex", "Unsalted MD5 digest is insecure; support-assisted reset required."),
            40: ("sha1_hex", "Unsalted SHA-1 digest is insecure; support-assisted reset required."),
            64: (
                "sha256_hex",
                "Unsalted SHA-256 digest is insecure; support-assisted reset required.",
            ),
            128: (
                "sha512_hex",
                "Unsalted SHA-512 digest is insecure; support-assisted reset required.",
            ),
        }
        if hex_len in hex_formats:
            fmt, msg = hex_formats[hex_len]
            return HashClassification(
                category=HashCategory.INCOMPATIBLE,
                detected_format=fmt,
                compatible_with_current_auth=False,
                needs_rehash_on_login=False,
                is_strong_kdf=False,
                requires_reset_by_default=True,
                reason=msg,
            )

    if _WEAK_PREFIX_RE.match(raw):
        return HashClassification(
            category=HashCategory.INCOMPATIBLE,
            detected_format="weak_prefixed_hash",
            compatible_with_current_auth=False,
            needs_rehash_on_login=False,
            is_strong_kdf=False,
            requires_reset_by_default=True,
            reason="Weak legacy hash scheme is not acceptable; support-assisted reset required.",
        )

    return HashClassification(
        category=HashCategory.INCOMPATIBLE,
        detected_format="plaintext_or_unknown",
        compatible_with_current_auth=False,
        needs_rehash_on_login=False,
        is_strong_kdf=False,
        requires_reset_by_default=True,
        reason=(
            "Unrecognized or plaintext password format; support-assisted reset required."
        ),
    )


__all__ = [
    "HashCategory",
    "HashClassification",
    "LOCKED_SENTINEL_PREFIX",
    "NON_ARGON2_STRONG_CATEGORIES",
    "classify_password_hash",
    "generate_locked_sentinel",
    "is_locked_sentinel",
]
