import uuid
from datetime import datetime, timezone
from enum import StrEnum

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    Uuid,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.base import Base


class UserRole(StrEnum):
    CUSTOMER = "Customer"
    AGENT = "Agent"
    ADMIN = "Admin"
    SUPPORT = "Support"


class VerificationLevel(StrEnum):
    BASIC = "Basic"
    VERIFIED = "Verified"


class AccountStatus(StrEnum):
    ACTIVE = "Active"
    BLOCKED = "Blocked"


def _allowed_values_sql(enum_cls: type[StrEnum]) -> str:
    return ", ".join(f"'{member.value}'" for member in enum_cls)


class User(Base):
    """SQLAlchemy model for the PayLink `users` table."""

    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint(
            f"role IN ({_allowed_values_sql(UserRole)})",
            name="ck_users_role",
        ),
        CheckConstraint(
            f"verification_level IN ({_allowed_values_sql(VerificationLevel)})",
            name="ck_users_verification_level",
        ),
        CheckConstraint(
            f"account_status IN ({_allowed_values_sql(AccountStatus)})",
            name="ck_users_account_status",
        ),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    full_name: Mapped[str] = mapped_column(String(255), nullable=False)
    email: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    phone_number: Mapped[str] = mapped_column(String(20), nullable=False, unique=True)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[str] = mapped_column(String(20), nullable=False)
    verification_level: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default=VerificationLevel.BASIC.value,
        server_default=VerificationLevel.BASIC.value,
    )
    account_status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default=AccountStatus.ACTIVE.value,
        server_default=AccountStatus.ACTIVE.value,
    )
    blocked_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
    )


# Enforces case-insensitive uniqueness at the database level only.
# It does NOT trim whitespace or normalize the stored email value;
# trimming and lowercase normalization must happen in the future service layer.
Index("uq_users_email_lower", func.lower(User.email), unique=True)


class DevicePlatform(StrEnum):
    ANDROID = "android"
    IOS = "ios"
    WEB = "web"


class UserDevice(Base):
    """One active Firebase installation associated with one PayLink user."""

    __tablename__ = "user_devices"

    __table_args__ = (
        CheckConstraint(
            "platform IN ('android', 'ios', 'web')",
            name="ck_user_devices_platform",
        ),
        Index(
            "uq_user_devices_fid",
            "firebase_installation_id",
            unique=True,
        ),
        Index(
            "ix_user_devices_user_active",
            "user_id",
            "is_active",
        ),
    )

    device_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.user_id", ondelete="CASCADE"),
        nullable=False,
    )

    firebase_installation_id: Mapped[str] = mapped_column(
        String(128),
        nullable=False,
    )

    platform: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
    )

    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default="true",
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
    )

    last_seen_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )