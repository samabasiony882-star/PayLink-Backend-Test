import re
import uuid
from datetime import datetime, timezone
from typing import Protocol

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.modules.users.exceptions import (
    BlockedAccountError,
    EmailAlreadyRegisteredError,
    InvalidCredentialsError,
    InvalidUserOperationError,
    PasswordHasherNotConfiguredError,
    PhoneAlreadyRegisteredError,
    UserError,
    UserNotFoundError,
)
from app.modules.users.models import AccountStatus, User, UserRole, VerificationLevel
from app.modules.users.schemas import (
    UserProfileUpdateRequest,
    UserRegisterRequest,
    normalize_email,
    normalize_full_name,
    validate_phone_number,
)


class PasswordHasher(Protocol):
    """Protocol for secure password hashing backends (e.g., argon2-cffi or pwdlib)."""

    def hash(self, password: str) -> str: ...

    def verify(self, password: str, password_hash: str) -> bool: ...


_EMAIL_CONSTRAINTS = frozenset({"uq_users_email_lower", "uq_users_email"})
_PHONE_CONSTRAINTS = frozenset({"uq_users_phone_number"})
_SQLITE_EMAIL_RE = re.compile(
    r"(?:unique constraint failed:\s*users\.email\b|\buq_users_email_lower\b|\buq_users_email\b)",
    re.IGNORECASE,
)
_SQLITE_PHONE_RE = re.compile(
    r"(?:unique constraint failed:\s*users\.phone_number\b|\buq_users_phone_number\b)",
    re.IGNORECASE,
)


def is_effectively_blocked(user: User, *, now_utc: datetime) -> bool:
    """Return True if the user is currently blocked (indefinitely or until a future time)."""
    if user.account_status != AccountStatus.BLOCKED.value:
        return False
    if user.blocked_until is None:
        return True
    blocked_until = user.blocked_until
    # SQLite returns naive datetimes even for DateTime(timezone=True).
    if blocked_until.tzinfo is None:
        blocked_until = blocked_until.replace(tzinfo=timezone.utc)
    return blocked_until > now_utc


def _translate_integrity_error(
    exc: IntegrityError,
    *,
    fallback_message: str,
) -> UserError:
    """Map exact unique constraint violations to domain exceptions without broad matching."""
    orig = getattr(exc, "orig", exc)
    constraint_name = getattr(getattr(orig, "diag", None), "constraint_name", None)
    if constraint_name is not None:
        if constraint_name in _EMAIL_CONSTRAINTS:
            return EmailAlreadyRegisteredError("Email address is already registered.")
        if constraint_name in _PHONE_CONSTRAINTS:
            return PhoneAlreadyRegisteredError("Phone number is already registered.")
        return InvalidUserOperationError(fallback_message)

    detail = str(orig)
    if _SQLITE_EMAIL_RE.search(detail):
        return EmailAlreadyRegisteredError("Email address is already registered.")
    if _SQLITE_PHONE_RE.search(detail):
        return PhoneAlreadyRegisteredError("Phone number is already registered.")
    return InvalidUserOperationError(fallback_message)


class UserService:
    """Service layer for PayLink user registration, lookup, profile updates, and auth.

    Transaction ownership:
        Methods never call ``session.commit()``. Write operations run inside a
        savepoint (``session.begin_nested()``) so callers control the outer
        transaction boundary.

    Password hashing:
        No password hashing library is currently installed in this environment.
        Callers must inject a secure ``PasswordHasher`` (e.g., backed by
        ``argon2-cffi`` or ``pwdlib[argon2]``). Calling registration or
        authentication without one raises ``PasswordHasherNotConfiguredError``.
    """

    def __init__(
        self,
        session: Session,
        password_hasher: PasswordHasher | None = None,
    ) -> None:
        self._session = session
        self._password_hasher = password_hasher

    def _require_hasher(self) -> PasswordHasher:
        if self._password_hasher is None:
            raise PasswordHasherNotConfiguredError(
                "No PasswordHasher configured. Install a secure hashing library "
                "(e.g., argon2-cffi or pwdlib[argon2]) and inject an implementation."
            )
        return self._password_hasher

    def register_customer(self, payload: UserRegisterRequest) -> User:
        """Register a new Customer account with Basic verification level (FR-1)."""
        hasher = self._require_hasher()
        normalized_email = normalize_email(payload.email)
        normalized_name = normalize_full_name(payload.full_name)
        normalized_phone = validate_phone_number(payload.phone_number)

        existing_email = self._session.scalar(
            select(User.user_id).where(func.lower(User.email) == normalized_email)
        )
        if existing_email is not None:
            raise EmailAlreadyRegisteredError("Email address is already registered.")

        existing_phone = self._session.scalar(
            select(User.user_id).where(User.phone_number == normalized_phone)
        )
        if existing_phone is not None:
            raise PhoneAlreadyRegisteredError("Phone number is already registered.")

        password_hash = hasher.hash(payload.password)
        if not password_hash or password_hash == payload.password:
            raise InvalidUserOperationError("Password hasher returned an invalid hash.")

        user = User(
            full_name=normalized_name,
            email=normalized_email,
            phone_number=normalized_phone,
            password_hash=password_hash,
            role=UserRole.CUSTOMER.value,
            verification_level=VerificationLevel.BASIC.value,
            account_status=AccountStatus.ACTIVE.value,
            blocked_until=None,
        )
        try:
            with self._session.begin_nested():
                self._session.add(user)
                self._session.flush()
        except IntegrityError as exc:
            raise _translate_integrity_error(
                exc,
                fallback_message="Unable to register user due to a constraint violation.",
            ) from exc
        except SQLAlchemyError as exc:
            raise UserError("Failed to register user due to a database error.") from exc
        return user

    def get_user_by_id(self, user_id: uuid.UUID) -> User:
        """Retrieve a user by primary key."""
        user = self._session.scalar(select(User).where(User.user_id == user_id))
        if user is None:
            raise UserNotFoundError("User was not found.")
        return user

    def get_user_by_email(self, email: str) -> User:
        """Retrieve a user by normalized (trimmed, lowercased) email."""
        try:
            normalized_email = normalize_email(email)
        except ValueError as exc:
            raise InvalidUserOperationError(str(exc)) from exc

        user = self._session.scalar(
            select(User).where(func.lower(User.email) == normalized_email)
        )
        if user is None:
            raise UserNotFoundError("User was not found.")
        return user

    def get_profile(self, user_id: uuid.UUID) -> User:
        """Retrieve a user's profile record."""
        return self.get_user_by_id(user_id)

    def update_profile(
        self,
        user_id: uuid.UUID,
        payload: UserProfileUpdateRequest,
    ) -> User:
        """Update allowed self-service profile fields (`full_name`, `phone_number`)."""
        if payload.full_name is None and payload.phone_number is None:
            raise InvalidUserOperationError(
                "At least one updatable profile field must be provided."
            )

        try:
            with self._session.begin_nested():
                user = self._session.scalar(
                    select(User).where(User.user_id == user_id).with_for_update()
                )
                if user is None:
                    raise UserNotFoundError("User was not found.")

                if payload.full_name is not None:
                    user.full_name = normalize_full_name(payload.full_name)

                if payload.phone_number is not None:
                    normalized_phone = validate_phone_number(payload.phone_number)
                    if normalized_phone != user.phone_number:
                        existing_phone = self._session.scalar(
                            select(User.user_id).where(
                                User.phone_number == normalized_phone,
                                User.user_id != user.user_id,
                            )
                        )
                        if existing_phone is not None:
                            raise PhoneAlreadyRegisteredError(
                                "Phone number is already registered."
                            )
                        user.phone_number = normalized_phone

                self._session.flush()
        except UserError:
            raise
        except IntegrityError as exc:
            raise _translate_integrity_error(
                exc,
                fallback_message="Unable to update profile due to a constraint violation.",
            ) from exc
        except SQLAlchemyError as exc:
            raise UserError("Failed to update profile due to a database error.") from exc
        return user

    def authenticate(self, email: str, password: str) -> User:
        """Verify email/password credentials and reject blocked accounts."""
        hasher = self._require_hasher()
        try:
            normalized_email = normalize_email(email)
        except ValueError as exc:
            raise InvalidCredentialsError("Invalid email or password.") from exc

        if not isinstance(password, str) or not password:
            raise InvalidCredentialsError("Invalid email or password.")

        user = self._session.scalar(
            select(User).where(func.lower(User.email) == normalized_email)
        )
        if user is None:
            raise InvalidCredentialsError("Invalid email or password.")

        if not hasher.verify(password, user.password_hash):
            raise InvalidCredentialsError("Invalid email or password.")

        if is_effectively_blocked(user, now_utc=datetime.now(timezone.utc)):
            raise BlockedAccountError("Account is currently blocked.")

        return user

    def block_account(
        self,
        user_id: uuid.UUID,
        *,
        blocked_until: datetime | None = None,
    ) -> User:
        """Mark a user account as Blocked (FR-21).

        RBAC (Support role check) and AuditLog creation must be performed by the
        calling authorization/orchestration layer. No default block duration is
        assumed.
        """
        if blocked_until is not None:
            if blocked_until.tzinfo is None:
                raise InvalidUserOperationError("blocked_until must be timezone-aware.")
            blocked_until = blocked_until.astimezone(timezone.utc)

        try:
            with self._session.begin_nested():
                user = self._session.scalar(
                    select(User).where(User.user_id == user_id).with_for_update()
                )
                if user is None:
                    raise UserNotFoundError("User was not found.")

                user.account_status = AccountStatus.BLOCKED.value
                user.blocked_until = blocked_until
                self._session.flush()
        except UserError:
            raise
        except SQLAlchemyError as exc:
            raise UserError("Failed to block account due to a database error.") from exc
        return user

    def unblock_account(self, user_id: uuid.UUID) -> User:
        """Mark a user account as Active and clear `blocked_until` (FR-21).

        RBAC (Support role check) and AuditLog creation must be performed by the
        calling authorization/orchestration layer.
        """
        try:
            with self._session.begin_nested():
                user = self._session.scalar(
                    select(User).where(User.user_id == user_id).with_for_update()
                )
                if user is None:
                    raise UserNotFoundError("User was not found.")

                user.account_status = AccountStatus.ACTIVE.value
                user.blocked_until = None
                self._session.flush()
        except UserError:
            raise
        except SQLAlchemyError as exc:
            raise UserError("Failed to unblock account due to a database error.") from exc
        return user
