"""Argon2id password hashing and constant-time anti-enumeration verification (T-010)."""

from __future__ import annotations

from argon2 import PasswordHasher, Type
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

# Explicit OWASP-aligned Argon2id parameters (ARCH §4.6, SPEC AC-5, AC-8).
ARGON2_TIME_COST = 3
ARGON2_MEMORY_COST = 65_536  # 64 MiB
ARGON2_PARALLELISM = 4
ARGON2_HASH_LEN = 32
ARGON2_SALT_LEN = 16

PASSWORD_HASHER = PasswordHasher(
    time_cost=ARGON2_TIME_COST,
    memory_cost=ARGON2_MEMORY_COST,
    parallelism=ARGON2_PARALLELISM,
    hash_len=ARGON2_HASH_LEN,
    salt_len=ARGON2_SALT_LEN,
    type=Type.ID,
)

# Precomputed valid Argon2id hash with identical parameters (m=65536, t=3, p=4) used to
# equalize login timing for unknown usernames, inactive accounts, and malformed hashes.
DUMMY_PASSWORD_HASH = (
    "$argon2id$v=19$m=65536,t=3,p=4$"
    "u5f0hcFtxhvDLHufCgM5iw$1hN1JJCQ3rXjJMPmdPpJoig3/VHsOYn66uLck1jgYpI"
)


def hash_password(password: str) -> str:
    """Hash a plaintext password using Argon2id with a fresh random cryptographic salt."""
    if not isinstance(password, str) or not password:
        raise ValueError("Password must be a non-empty string.")
    return PASSWORD_HASHER.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    """Verify a plaintext password against a stored Argon2id hash.

    Returns ``False`` (never raising) for mismatches or invalid/malformed hashes.
    """
    if not isinstance(password_hash, str) or not password_hash:
        return False
    if not isinstance(password, str):
        return False
    try:
        return bool(PASSWORD_HASHER.verify(password_hash, password))
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def verify_dummy_password(password: str) -> None:
    """Perform constant-time Argon2id verification against the precomputed dummy hash."""
    candidate = password if isinstance(password, str) else ""
    try:
        PASSWORD_HASHER.verify(DUMMY_PASSWORD_HASH, candidate)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return None


def verify_password_constant_time(password_hash: str | None, password: str) -> bool:
    """Verify password while always incurring full Argon2id work to resist timing probes.

    If ``password_hash`` is missing or malformed (which would otherwise short-circuit
    inside ``argon2-cffi``), falls back to verifying against ``DUMMY_PASSWORD_HASH``
    before returning ``False``.
    """
    if not isinstance(password_hash, str) or not password_hash:
        verify_dummy_password(password)
        return False
    if not isinstance(password, str):
        verify_dummy_password("")
        return False
    try:
        return bool(PASSWORD_HASHER.verify(password_hash, password))
    except VerifyMismatchError:
        return False
    except (VerificationError, InvalidHashError):
        verify_dummy_password(password)
        return False


def needs_rehash(password_hash: str) -> bool:
    """Return True if a stored hash uses weaker/outdated Argon2 parameters or invalid format."""
    if not isinstance(password_hash, str) or not password_hash:
        return True
    try:
        return bool(PASSWORD_HASHER.check_needs_rehash(password_hash))
    except InvalidHashError:
        return True


__all__ = [
    "ARGON2_HASH_LEN",
    "ARGON2_MEMORY_COST",
    "ARGON2_PARALLELISM",
    "ARGON2_SALT_LEN",
    "ARGON2_TIME_COST",
    "DUMMY_PASSWORD_HASH",
    "PASSWORD_HASHER",
    "hash_password",
    "needs_rehash",
    "verify_dummy_password",
    "verify_password",
    "verify_password_constant_time",
]
