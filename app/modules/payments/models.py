import uuid
from datetime import datetime, timezone
from decimal import Decimal
from enum import StrEnum

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.base import Base
from app.modules.billers.models import BillerService
from app.modules.users.models import User


class PaymentState(StrEnum):
    INITIATED = "Initiated"
    FUNDS_HELD = "FundsHeld"
    REJECTED = "Rejected"
    SENT_TO_BILLER = "SentToBiller"
    COMPLETED = "Completed"
    FAILED = "Failed"
    UNKNOWN = "Unknown"
    REFUNDED = "Refunded"


def _allowed_values_sql(enum_cls: type[StrEnum]) -> str:
    return ", ".join(f"'{member.value}'" for member in enum_cls)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class Payment(Base):
    """SQLAlchemy model for the PayLink `payments` table."""

    __tablename__ = "payments"
    __table_args__ = (
        UniqueConstraint(
            "customer_id",
            "idempotency_key",
            name="uq_payments_customer_id_idempotency_key",
        ),
        CheckConstraint(
            f"current_state IN ({_allowed_values_sql(PaymentState)})",
            name="ck_payments_current_state",
        ),
        CheckConstraint(
            "bill_amount > 0",
            name="ck_payments_bill_amount",
        ),
        CheckConstraint(
            "service_fee >= 0",
            name="ck_payments_service_fee",
        ),
        CheckConstraint(
            "total_amount = bill_amount + service_fee",
            name="ck_payments_total_amount",
        ),
        CheckConstraint(
            "retry_count >= 0",
            name="ck_payments_retry_count",
        ),
        Index(
            "ix_payments_customer_id_created_at",
            "customer_id",
            "created_at",
        ),
        Index(
        "ix_payments_state_next_retry_at",
        "current_state",
        "next_retry_at",
    ),
    )

    payment_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    reference_number: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        unique=True,
    )
    idempotency_key: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
    )
    customer_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.user_id"),
        nullable=False,
    )
    agent_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.user_id"),
        nullable=True,
    )
    service_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("biller_services.service_id"),
        nullable=False,
    )
    account_identifier: Mapped[str] = mapped_column(
        String(100),
        nullable=False,
    )
    bill_amount: Mapped[Decimal] = mapped_column(
        Numeric(12, 2),
        nullable=False,
    )
    service_fee: Mapped[Decimal] = mapped_column(
        Numeric(12, 2),
        nullable=False,
    )
    total_amount: Mapped[Decimal] = mapped_column(
        Numeric(12, 2),
        nullable=False,
    )
    current_state: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default=PaymentState.INITIATED.value,
        server_default=PaymentState.INITIATED.value,
    )
    retry_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default="0",
    )
    next_retry_at: Mapped[datetime | None] = mapped_column(
    DateTime(timezone=True),
    nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utc_now,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utc_now,
        onupdate=_utc_now,
        server_default=func.now(),
    )

    customer: Mapped[User] = relationship("User", foreign_keys=[customer_id])
    agent: Mapped[User | None] = relationship("User", foreign_keys=[agent_id])
    service: Mapped[BillerService] = relationship("BillerService")


class PaymentStateHistory(Base):
    """SQLAlchemy model for the PayLink `payment_state_history` table."""

    __tablename__ = "payment_state_history"
    __table_args__ = (
        CheckConstraint(
            f"from_state IS NULL OR from_state IN ({_allowed_values_sql(PaymentState)})",
            name="ck_payment_state_history_from_state",
        ),
        CheckConstraint(
            f"to_state IN ({_allowed_values_sql(PaymentState)})",
            name="ck_payment_state_history_to_state",
        ),
        Index(
            "ix_payment_state_history_payment_id_transitioned_at",
            "payment_id",
            "transitioned_at",
        ),
    )

    history_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    payment_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("payments.payment_id"),
        nullable=False,
    )
    from_state: Mapped[str | None] = mapped_column(
        String(20),
        nullable=True,
    )
    to_state: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
    )
    trigger_event: Mapped[str] = mapped_column(
        String(100),
        nullable=False,
    )
    reason: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )
    transitioned_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utc_now,
        server_default=func.now(),
    )

    payment: Mapped[Payment] = relationship("Payment", foreign_keys=[payment_id])


class RefundStatus(StrEnum):
    PENDING = "Pending"
    APPROVED = "Approved"
    REJECTED = "Rejected"


class RefundRequest(Base):
    """SQLAlchemy model for the PayLink `refund_requests` table."""

    __tablename__ = "refund_requests"
    __table_args__ = (
        CheckConstraint(
            "refund_amount > 0",
            name="ck_refund_requests_refund_amount",
        ),
        CheckConstraint(
            f"status IN ({_allowed_values_sql(RefundStatus)})",
            name="ck_refund_requests_status",
        ),
    )

    refund_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    payment_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("payments.payment_id"),
        nullable=False,
    )
    requested_by_user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.user_id"),
        nullable=False,
    )
    reviewed_by_support_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.user_id"),
        nullable=True,
    )
    refund_amount: Mapped[Decimal] = mapped_column(
        Numeric(12, 2),
        nullable=False,
    )
    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default=RefundStatus.PENDING.value,
        server_default=RefundStatus.PENDING.value,
    )
    reason: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utc_now,
        server_default=func.now(),
    )
    resolved_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    payment: Mapped[Payment] = relationship("Payment", foreign_keys=[payment_id])
    requested_by_user: Mapped[User] = relationship(
        "User", foreign_keys=[requested_by_user_id]
    )
    reviewed_by_support: Mapped[User | None] = relationship(
        "User", foreign_keys=[reviewed_by_support_id]
    )
