import re
import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.modules.users.models import AccountStatus, UserRole, VerificationLevel

from app.modules.users.models import (
    AccountStatus,
    DevicePlatform,
    UserRole,
    VerificationLevel,
)

# Basic syntactic email check used because `email-validator` is not installed.
# Install `email-validator` and switch to `pydantic.EmailStr` for full RFC checks.
_BASIC_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def normalize_email(value: str) -> str:
    """Trim whitespace, lowercase, and validate basic email structure."""
    if not isinstance(value, str):
        raise ValueError("Email must be a string.")
    normalized = value.strip().lower()
    if not normalized:
        raise ValueError("Email must not be blank.")
    if len(normalized) > 255:
        raise ValueError("Email must not exceed 255 characters.")
    if not _BASIC_EMAIL_RE.match(normalized):
        raise ValueError("Invalid email address format.")
    return normalized


def normalize_full_name(value: str) -> str:
    """Trim whitespace and reject blank or overlong full names."""
    if not isinstance(value, str):
        raise ValueError("Full name must be a string.")
    normalized = value.strip()
    if not normalized:
        raise ValueError("Full name must not be blank.")
    if len(normalized) > 255:
        raise ValueError("Full name must not exceed 255 characters.")
    return normalized


def validate_phone_number(value: str) -> str:
    """Trim whitespace and enforce non-blank length matching DB String(20).

    Does not assume a country code or apply undocumented E.164 rules.
    """
    if not isinstance(value, str):
        raise ValueError("Phone number must be a string.")
    normalized = value.strip()
    if not normalized:
        raise ValueError("Phone number must not be blank.")
    if len(normalized) > 20:
        raise ValueError("Phone number must not exceed 20 characters.")
    return normalized


class UserRegisterRequest(BaseModel):
    """Public registration payload (FR-1).

    Privileged fields (`role`, `verification_level`, `account_status`,
    `blocked_until`) and `password_hash` are strictly rejected via extra="forbid".
    """

    model_config = ConfigDict(extra="forbid")

    full_name: str
    email: str
    phone_number: str
    password: str = Field(..., min_length=8, max_length=128)

    @field_validator("full_name")
    @classmethod
    def _validate_full_name(cls, value: str) -> str:
        return normalize_full_name(value)

    @field_validator("email")
    @classmethod
    def _validate_email(cls, value: str) -> str:
        return normalize_email(value)

    @field_validator("phone_number")
    @classmethod
    def _validate_phone(cls, value: str) -> str:
        return validate_phone_number(value)


class UserLoginRequest(BaseModel):
    """Credentials payload for user authentication."""

    model_config = ConfigDict(extra="forbid")

    email: str
    password: str = Field(..., min_length=1, max_length=128)

    @field_validator("email")
    @classmethod
    def _validate_email(cls, value: str) -> str:
        return normalize_email(value)


class UserProfileUpdateRequest(BaseModel):
    """Allowed self-service profile update payload.

    Protected fields (`email`, `role`, `verification_level`, `account_status`,
    `blocked_until`, `password_hash`) are strictly forbidden.
    """

    model_config = ConfigDict(extra="forbid")

    full_name: str | None = None
    phone_number: str | None = None

    @field_validator("full_name")
    @classmethod
    def _validate_full_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return normalize_full_name(value)

    @field_validator("phone_number")
    @classmethod
    def _validate_phone(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return validate_phone_number(value)


class UserAccountBlockRequest(BaseModel):
    """Support payload to block an account (FR-21).

    No default block duration is assumed; `blocked_until` is optional.
    """

    model_config = ConfigDict(extra="forbid")

    reason: str
    blocked_until: datetime | None = None

    @field_validator("reason")
    @classmethod
    def _validate_reason(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("Reason must not be blank.")
        return normalized

    @field_validator("blocked_until")
    @classmethod
    def _validate_blocked_until(cls, value: datetime | None) -> datetime | None:
        if value is not None and value.tzinfo is None:
            raise ValueError("blocked_until must be timezone-aware.")
        return value


class UserAccountUnblockRequest(BaseModel):
    """Support payload to unblock an account (FR-21)."""

    model_config = ConfigDict(extra="forbid")

    reason: str

    @field_validator("reason")
    @classmethod
    def _validate_reason(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("Reason must not be blank.")
        return normalized


class UserResponse(BaseModel):
    """Public user/profile response schema (never includes password_hash)."""

    model_config = ConfigDict(from_attributes=True)

    user_id: uuid.UUID
    full_name: str
    email: str
    phone_number: str
    role: UserRole
    verification_level: VerificationLevel
    account_status: AccountStatus
    blocked_until: datetime | None
    created_at: datetime


class TokenResponse(BaseModel):
    """Authentication response returning a bearer JWT and public user profile."""

    access_token: str
    token_type: str = "bearer"
    expires_in: int
    user: UserResponse

class UserDeviceRegisterRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    firebase_installation_id: str = Field(min_length=1, max_length=128)
    platform: DevicePlatform

    @field_validator("firebase_installation_id")
    @classmethod
    def validate_installation_id(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Firebase installation ID cannot be blank.")
        return value


class UserDeviceRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    device_id: uuid.UUID
    platform: DevicePlatform
    is_active: bool
    created_at: datetime
    last_seen_at: datetime | None
