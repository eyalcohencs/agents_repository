"""Pure-stdlib legacy KDF verifiers (PBKDF2-SHA256 and scrypt) for T-019.

Provided without adding third-party dependencies so legacy PBKDF2-SHA256 and scrypt hashes
can be verified during migration testing or wired into an optional future auth rehash hook
if ``T-029`` discovers non-Argon2 legacy hashes in production.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import re
import secrets

_WERKZEUG_PBKDF2_RE = re.compile(r"^pbkdf2:sha256(?::(\d+))?\$([^$]+)\$([0-9a-fA-F]+)$")
_DJANGO_PBKDF2_RE = re.compile(r"^pbkdf2_sha256\$(\d+)\$([^$]+)\$([A-Za-z0-9+/=]+)$")
_PASSLIB_PBKDF2_RE = re.compile(r"^\$pbkdf2-sha256\$(\d+)\$([A-Za-z0-9./]+)\$([A-Za-z0-9./]+)$")
_WERKZEUG_SCRYPT_RE = re.compile(r"^scrypt:(\d+):(\d+):(\d+)\$([^$]+)\$([0-9a-fA-F]+)$")
_MCF_SCRYPT_RE = re.compile(
    r"^\$scrypt\$ln=(\d+),r=(\d+),p=(\d+)\$([A-Za-z0-9+/=.]+)\$([A-Za-z0-9+/=.]+)$"
)

# Guardrails against denial-of-service from corrupted/malicious KDF parameters.
_MAX_PBKDF2_ITERATIONS = 10_000_000
_MAX_SCRYPT_MEM_BYTES = 128 * 1024 * 1024  # 128 MiB
_MAX_SCRYPT_P = 16


def _decode_ab64(token: str) -> bytes | None:
    """Decode passlib adapted base64 (`.` replaces `+`, unpadded)."""
    standard = token.replace(".", "+")
    padding = "=" * ((4 - len(standard) % 4) % 4)
    try:
        return base64.b64decode(standard + padding, validate=True)
    except (binascii.Error, ValueError):
        return None


def _decode_b64_flexible(token: str) -> bytes | None:
    """Decode standard or passlib-adapted base64 with optional padding."""
    if "." in token:
        return _decode_ab64(token)
    stripped = token.rstrip("=")
    padding = "=" * ((4 - len(stripped) % 4) % 4)
    try:
        return base64.b64decode(stripped + padding, validate=True)
    except (binascii.Error, ValueError):
        return None


def verify_legacy_pbkdf2_sha256(password_hash: str, password: str) -> bool:
    """Verify Werkzeug, Django, or Passlib PBKDF2-SHA256 hashes in constant time."""
    if not isinstance(password_hash, str) or not isinstance(password, str) or not password_hash:
        return False

    raw = password_hash.strip()
    password_bytes = password.encode("utf-8")

    werkzeug_match = _WERKZEUG_PBKDF2_RE.fullmatch(raw)
    if werkzeug_match is not None:
        iterations_str, salt, digest_hex = werkzeug_match.groups()
        iterations = int(iterations_str) if iterations_str is not None else 260_000
        if iterations < 1 or iterations > _MAX_PBKDF2_ITERATIONS or len(digest_hex) != 64:
            return False
        try:
            expected = bytes.fromhex(digest_hex)
        except ValueError:
            return False
        derived = hashlib.pbkdf2_hmac(
            "sha256",
            password_bytes,
            salt.encode("utf-8"),
            iterations,
            dklen=len(expected),
        )
        return hmac.compare_digest(derived, expected)

    django_match = _DJANGO_PBKDF2_RE.fullmatch(raw)
    if django_match is not None:
        iterations_str, salt, digest_b64 = django_match.groups()
        iterations = int(iterations_str)
        if iterations < 1 or iterations > _MAX_PBKDF2_ITERATIONS:
            return False
        try:
            expected = base64.b64decode(digest_b64, validate=True)
        except (binascii.Error, ValueError):
            return False
        if len(expected) != 32:
            return False
        derived = hashlib.pbkdf2_hmac(
            "sha256",
            password_bytes,
            salt.encode("utf-8"),
            iterations,
            dklen=32,
        )
        return hmac.compare_digest(derived, expected)

    passlib_match = _PASSLIB_PBKDF2_RE.fullmatch(raw)
    if passlib_match is not None:
        rounds_str, salt_ab64, digest_ab64 = passlib_match.groups()
        rounds = int(rounds_str)
        if rounds < 1 or rounds > _MAX_PBKDF2_ITERATIONS:
            return False
        salt_bytes = _decode_ab64(salt_ab64)
        expected_opt = _decode_ab64(digest_ab64)
        if salt_bytes is None or expected_opt is None or len(expected_opt) != 32:
            return False
        derived = hashlib.pbkdf2_hmac(
            "sha256",
            password_bytes,
            salt_bytes,
            rounds,
            dklen=32,
        )
        return hmac.compare_digest(derived, expected_opt)

    return False


def verify_legacy_scrypt(password_hash: str, password: str) -> bool:
    """Verify Werkzeug or MCF/Passlib scrypt hashes in constant time."""
    if not isinstance(password_hash, str) or not isinstance(password, str) or not password_hash:
        return False

    raw = password_hash.strip()
    password_bytes = password.encode("utf-8")

    werkzeug_match = _WERKZEUG_SCRYPT_RE.fullmatch(raw)
    if werkzeug_match is not None:
        n_str, r_str, p_str, salt, digest_hex = werkzeug_match.groups()
        n_val, r_val, p_val = int(n_str), int(r_str), int(p_str)
        if (
            n_val < 2
            or (n_val & (n_val - 1)) != 0
            or r_val < 1
            or p_val < 1
            or p_val > _MAX_SCRYPT_P
        ):
            return False
        if len(digest_hex) < 32 or len(digest_hex) % 2 != 0:
            return False
        estimated_mem = 128 * n_val * r_val
        if estimated_mem > _MAX_SCRYPT_MEM_BYTES:
            return False
        try:
            expected = bytes.fromhex(digest_hex)
            derived = hashlib.scrypt(
                password_bytes,
                salt=salt.encode("utf-8"),
                n=n_val,
                r=r_val,
                p=p_val,
                maxmem=_MAX_SCRYPT_MEM_BYTES + 1024 * 1024,
                dklen=len(expected),
            )
        except (ValueError, OverflowError):
            return False
        return hmac.compare_digest(derived, expected)

    mcf_match = _MCF_SCRYPT_RE.fullmatch(raw)
    if mcf_match is not None:
        ln_str, r_str, p_str, salt_b64, digest_b64 = mcf_match.groups()
        ln_val, r_val, p_val = int(ln_str), int(r_str), int(p_str)
        if ln_val < 1 or ln_val > 22 or r_val < 1 or p_val < 1 or p_val > _MAX_SCRYPT_P:
            return False
        n_val = 1 << ln_val
        estimated_mem = 128 * n_val * r_val
        if estimated_mem > _MAX_SCRYPT_MEM_BYTES:
            return False
        salt_bytes = _decode_b64_flexible(salt_b64)
        expected_opt = _decode_b64_flexible(digest_b64)
        if salt_bytes is None or expected_opt is None or len(expected_opt) < 16:
            return False
        try:
            derived = hashlib.scrypt(
                password_bytes,
                salt=salt_bytes,
                n=n_val,
                r=r_val,
                p=p_val,
                maxmem=_MAX_SCRYPT_MEM_BYTES + 1024 * 1024,
                dklen=len(expected_opt),
            )
        except (ValueError, OverflowError):
            return False
        return hmac.compare_digest(derived, expected_opt)

    return False


def verify_legacy_kdf(password_hash: str, password: str) -> bool:
    """Verify any supported pure-stdlib legacy KDF hash (PBKDF2-SHA256 or scrypt)."""
    if not isinstance(password_hash, str) or not isinstance(password, str):
        return False
    raw = password_hash.strip()
    if raw.startswith(("pbkdf2:sha256", "pbkdf2_sha256$", "$pbkdf2-sha256$")):
        return verify_legacy_pbkdf2_sha256(raw, password)
    if raw.startswith(("scrypt:", "$scrypt$")):
        return verify_legacy_scrypt(raw, password)
    return False


def hash_werkzeug_pbkdf2_sha256(
    password: str,
    *,
    iterations: int = 260_000,
    salt: str | None = None,
) -> str:
    """Generate a Werkzeug-formatted PBKDF2-SHA256 hash (for synthetic legacy fixtures)."""
    resolved_salt = salt if salt is not None else secrets.token_hex(8)
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        resolved_salt.encode("utf-8"),
        iterations,
        dklen=32,
    )
    return f"pbkdf2:sha256:{iterations}${resolved_salt}${digest.hex()}"


def hash_django_pbkdf2_sha256(
    password: str,
    *,
    iterations: int = 260_000,
    salt: str | None = None,
) -> str:
    """Generate a Django-formatted PBKDF2-SHA256 hash (for synthetic legacy fixtures)."""
    resolved_salt = salt if salt is not None else secrets.token_urlsafe(12)
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        resolved_salt.encode("utf-8"),
        iterations,
        dklen=32,
    )
    encoded = base64.b64encode(digest).decode("ascii")
    return f"pbkdf2_sha256${iterations}${resolved_salt}${encoded}"


def hash_werkzeug_scrypt(
    password: str,
    *,
    n: int = 16384,
    r: int = 8,
    p: int = 1,
    salt: str | None = None,
    dklen: int = 64,
) -> str:
    """Generate a Werkzeug-formatted scrypt hash (for synthetic legacy fixtures)."""
    resolved_salt = salt if salt is not None else secrets.token_hex(8)
    digest = hashlib.scrypt(
        password.encode("utf-8"),
        salt=resolved_salt.encode("utf-8"),
        n=n,
        r=r,
        p=p,
        maxmem=_MAX_SCRYPT_MEM_BYTES + 1024 * 1024,
        dklen=dklen,
    )
    return f"scrypt:{n}:{r}:{p}${resolved_salt}${digest.hex()}"


__all__ = [
    "hash_django_pbkdf2_sha256",
    "hash_werkzeug_pbkdf2_sha256",
    "hash_werkzeug_scrypt",
    "verify_legacy_kdf",
    "verify_legacy_pbkdf2_sha256",
    "verify_legacy_scrypt",
]
