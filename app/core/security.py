import uuid
from datetime import datetime, timedelta, timezone
from functools import lru_cache

import jwt
from argon2 import PasswordHasher as _Argon2Hasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from pydantic import ValidationError

from app.core.config import AuthSettings, get_auth_settings


class SecurityError(Exception):
    """Base exception for authentication and security errors."""


class AuthConfigurationError(SecurityError):
    """Raised when required authentication settings (e.g., JWT secret) are missing."""


class InvalidTokenError(SecurityError):
    """Raised when an access token is invalid, malformed, or expired."""


class Argon2PasswordHasher:
    """PasswordHasher implementation backed by argon2-cffi (Argon2id)."""

    def __init__(self) -> None:
        self._hasher = _Argon2Hasher()

    def hash(self, password: str) -> str:
        return self._hasher.hash(password)

    def verify(self, password: str, password_hash: str) -> bool:
        try:
            return self._hasher.verify(password_hash, password)
        except (VerifyMismatchError, InvalidHashError, VerificationError):
            return False


@lru_cache
def get_password_hasher() -> Argon2PasswordHasher:
    """Return the shared Argon2 password hasher instance."""
    return Argon2PasswordHasher()


def _resolve_auth_settings(settings: AuthSettings | None) -> AuthSettings:
    if settings is not None:
        return settings
    try:
        return get_auth_settings()
    except ValidationError as exc:
        raise AuthConfigurationError(
            "Authentication settings are not configured (set JWT_SECRET_KEY)."
        ) from exc


def create_access_token(
    subject: uuid.UUID,
    *,
    expires_delta: timedelta | None = None,
    settings: AuthSettings | None = None,
) -> tuple[str, int]:
    """Create a signed JWT access token with minimal standard claims (sub, iat, exp)."""
    cfg = _resolve_auth_settings(settings)
    now = datetime.now(timezone.utc)
    lifetime = (
        expires_delta
        if expires_delta is not None
        else timedelta(minutes=cfg.jwt_access_token_expire_minutes)
    )
    expires_at = now + lifetime
    payload = {
        "sub": str(subject),
        "iat": int(now.timestamp()),
        "exp": int(expires_at.timestamp()),
    }
    token = jwt.encode(payload, cfg.jwt_secret_key, algorithm=cfg.jwt_algorithm)
    return token, max(0, int(lifetime.total_seconds()))


def decode_access_token(
    token: str,
    *,
    settings: AuthSettings | None = None,
) -> uuid.UUID:
    """Verify a JWT access token and return its UUID subject claim."""
    cfg = _resolve_auth_settings(settings)
    if not token or not isinstance(token, str):
        raise InvalidTokenError("Invalid authentication token.")
    try:
        payload = jwt.decode(
            token,
            cfg.jwt_secret_key,
            algorithms=[cfg.jwt_algorithm],
            options={"require": ["sub", "iat", "exp"]},
        )
    except jwt.PyJWTError as exc:
        raise InvalidTokenError("Invalid or expired authentication token.") from exc

    sub = payload.get("sub")
    if not isinstance(sub, str):
        raise InvalidTokenError("Invalid authentication token subject.")
    try:
        return uuid.UUID(sub)
    except ValueError as exc:
        raise InvalidTokenError("Invalid authentication token subject.") from exc
