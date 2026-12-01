"""Passwords, JWTs and API keys."""

import hashlib
import secrets
from datetime import UTC, datetime, timedelta
from uuid import UUID

import bcrypt
import jwt

from app.config import get_settings

API_KEY_PREFIX = "tg_"


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return bcrypt.checkpw(password.encode(), password_hash.encode())
    except ValueError:
        return False


# A real bcrypt hash to compare against when the user does not exist, so a
# failed login takes the same time whether or not the email is registered.
DUMMY_PASSWORD_HASH = hash_password(secrets.token_urlsafe(16))


def create_access_token(user_id: UUID, tenant_id: UUID, role: str) -> tuple[str, int]:
    s = get_settings()
    now = datetime.now(UTC)
    ttl = timedelta(minutes=s.jwt_ttl_minutes)
    claims = {
        "sub": str(user_id),
        "tid": str(tenant_id),
        "role": role,
        "iss": s.jwt_issuer,
        "iat": now,
        "exp": now + ttl,
        "typ": "access",
    }
    return jwt.encode(claims, s.jwt_secret, algorithm=s.jwt_algorithm), int(ttl.total_seconds())


def decode_access_token(token: str) -> dict:
    """Raises jwt.PyJWTError if the token is invalid, expired or the wrong type."""
    s = get_settings()
    claims = jwt.decode(
        token,
        s.jwt_secret,
        algorithms=[s.jwt_algorithm],  # pinned: never trust the token's own "alg"
        issuer=s.jwt_issuer,
        options={"require": ["exp", "iat", "sub", "tid", "role"]},
    )
    if claims.get("typ") != "access":
        raise jwt.InvalidTokenError("not an access token")
    return claims


def generate_api_key() -> tuple[str, str, str]:
    """Returns (full_key, display_prefix, sha256_hash). Only the hash is stored."""
    key = API_KEY_PREFIX + secrets.token_urlsafe(32)
    return key, key[:10], hash_api_key(key)


def hash_api_key(key: str) -> str:
    # Keys carry 256 bits of randomness, so a fast hash is enough here
    # (bcrypt is for low-entropy human passwords).
    return hashlib.sha256(key.encode()).hexdigest()
