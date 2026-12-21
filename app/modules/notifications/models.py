import uuid
from datetime import datetime, timezone
from enum import StrEnum

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Integer, String, Text, Uuid, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.base import Base
from app.modules.payments.models import Payment
from app.modules.users.models import User


class NotificationChannel(StrEnum):
    SMS = "SMS"
    EMAIL = "Email"
    PUSH = "Push"


class NotificationStatus(StrEnum):
    PENDING = "Pending"
    DELIVERED = "Delivered"
    FAILED = "Failed"
    UNDELIVERED = "Undelivered"


def _allowed_values_sql(enum_cls: type[StrEnum]) -> str:
    return ", ".join(f"'{member.value}'" for member in enum_cls)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class Notification(Base):
    """SQLAlchemy model for the PayLink `notifications` table."""

    __tablename__ = "notifications"
    __table_args__ = (
        CheckConstraint(
            f"channel IN ({_allowed_values_sql(NotificationChannel)})",
            name="ck_notifications_channel",
        ),
        CheckConstraint(
            f"status IN ({_allowed_values_sql(NotificationStatus)})",
            name="ck_notifications_status",
        ),
        CheckConstraint(
            "retry_count >= 0",
            name="ck_notifications_retry_count",
        ),
    )

    notification_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.user_id"),
        nullable=False,
    )
    payment_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("payments.payment_id"),
        nullable=False,
    )
    channel: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
    )
    template_code: Mapped[str] = mapped_column(
        String(100),
        nullable=False,
    )
    payload: Mapped[str] = mapped_column(
        Text,
        nullable=False,
    )
    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default=NotificationStatus.PENDING.value,
        server_default=NotificationStatus.PENDING.value,
    )
    retry_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default="0",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utc_now,
        server_default=func.now(),
    )
    last_attempt_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    user: Mapped[User] = relationship("User", foreign_keys=[user_id])
    payment: Mapped[Payment] = relationship("Payment", foreign_keys=[payment_id])
