"""Password and secret hashing."""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets

from ..config import get_settings

_ALGO = "pbkdf2_sha256"


def hash_password(password: str, *, iterations: int | None = None) -> str:
    iterations = iterations or get_settings().password_iterations
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)
    return "$".join(
        [
            _ALGO,
            str(iterations),
            base64.b64encode(salt).decode(),
            base64.b64encode(digest).decode(),
        ]
    )


def verify_password(password: str, encoded: str) -> bool:
    try:
        algo, iterations, salt_b64, digest_b64 = encoded.split("$")
    except ValueError:
        return False
    if algo != _ALGO:
        return False
    salt = base64.b64decode(salt_b64)
    expected = base64.b64decode(digest_b64)
    actual = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, int(iterations))
    return hmac.compare_digest(actual, expected)


def password_problems(password: str) -> list[str]:
    problems = []
    if len(password) < 10:
        problems.append("must be at least 10 characters")
    if password.lower() == password or password.upper() == password:
        problems.append("must mix upper and lower case")
    if not any(ch.isdigit() for ch in password):
        problems.append("must contain a digit")
    return problems


def hash_token(token: str) -> str:
    """Hash for high-entropy random tokens (reset links, invitations)."""
    return hashlib.sha256(token.encode()).hexdigest()


def random_token(nbytes: int = 32) -> str:
    return secrets.token_urlsafe(nbytes)


# Device tokens ------------------------------------------------------------
# Device tokens look like ``fdt_<prefix>_<secret>``. The prefix is stored in
# clear text so the token row can be found without scanning, the full token
# is stored as a salted PBKDF2 hash because firmware sometimes logs it.

DEVICE_TOKEN_PREFIX = "fdt"
_DEVICE_TOKEN_ITERATIONS = 20000


def new_device_token() -> tuple[str, str, str]:
    prefix = secrets.token_hex(4)
    secret = secrets.token_urlsafe(24)
    token = f"{DEVICE_TOKEN_PREFIX}_{prefix}_{secret}"
    return token, prefix, hash_password(token, iterations=_DEVICE_TOKEN_ITERATIONS)


def split_device_token(token: str) -> str | None:
    parts = token.split("_", 2)
    if len(parts) != 3 or parts[0] != DEVICE_TOKEN_PREFIX:
        return None
    return parts[1]


def looks_like_device_token(token: str) -> bool:
    return token.startswith(f"{DEVICE_TOKEN_PREFIX}_")
