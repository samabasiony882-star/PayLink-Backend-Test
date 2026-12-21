import uuid
from datetime import datetime, timezone
from decimal import Decimal
from enum import StrEnum

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Numeric, String, Uuid, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.base import Base
from app.modules.payments.models import Payment
from app.modules.users.models import User


def _allowed_values_sql(enum_cls: type[StrEnum]) -> str:
    return ", ".join(f"'{member.value}'" for member in enum_cls)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class EntryType(StrEnum):
    TOP_UP = "TopUp"
    HOLD = "Hold"
    RELEASE = "Release"
    FINAL_CHARGE = "FinalCharge"
    FEE = "Fee"
    COMMISSION = "Commission"
    REFUND = "Refund"


class BalanceBucket(StrEnum):
    AVAILABLE = "Available"
    HELD = "Held"


class EntryDirection(StrEnum):
    CREDIT = "CREDIT"
    DEBIT = "DEBIT"


class Wallet(Base):
    """SQLAlchemy model for the PayLink `wallets` table."""

    __tablename__ = "wallets"
    __table_args__ = (
        CheckConstraint(
            "available_balance >= 0",
            name="ck_wallets_available_balance",
        ),
        CheckConstraint(
            "held_balance >= 0",
            name="ck_wallets_held_balance",
        ),
    )

    wallet_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.user_id"),
        nullable=False,
        unique=True,
    )
    currency: Mapped[str] = mapped_column(
        String(3),
        nullable=False,
        default="EGP",
        server_default="EGP",
    )
    available_balance: Mapped[Decimal] = mapped_column(
        Numeric(12, 2),
        nullable=False,
        default=Decimal("0.00"),
        server_default="0.00",
    )
    held_balance: Mapped[Decimal] = mapped_column(
        Numeric(12, 2),
        nullable=False,
        default=Decimal("0.00"),
        server_default="0.00",
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utc_now,
        onupdate=_utc_now,
        server_default=func.now(),
    )

    user: Mapped[User] = relationship("User")


class LedgerEntry(Base):
    """SQLAlchemy model for the PayLink `ledger_entries` table."""

    __tablename__ = "ledger_entries"
    __table_args__ = (
        CheckConstraint(
            f"entry_type IN ({_allowed_values_sql(EntryType)})",
            name="ck_ledger_entries_entry_type",
        ),
        CheckConstraint(
            "amount > 0",
            name="ck_ledger_entries_amount",
        ),
        CheckConstraint(
            f"balance_bucket IN ({_allowed_values_sql(BalanceBucket)})",
            name="ck_ledger_entries_balance_bucket",
        ),
        CheckConstraint(
            f"direction IN ({_allowed_values_sql(EntryDirection)})",
            name="ck_ledger_entries_direction",
        ),
        # Refunds credit only the customer's Available balance and must reference a payment.
        CheckConstraint(
            "(entry_type = 'TopUp' AND balance_bucket = 'Available' AND direction = 'CREDIT') OR "
            "(entry_type = 'Hold' AND balance_bucket = 'Available' AND direction = 'DEBIT') OR "
            "(entry_type = 'Hold' AND balance_bucket = 'Held' AND direction = 'CREDIT') OR "
            "(entry_type = 'Release' AND balance_bucket = 'Held' AND direction = 'DEBIT') OR "
            "(entry_type = 'Release' AND balance_bucket = 'Available' AND direction = 'CREDIT') OR "
            "(entry_type = 'FinalCharge' AND balance_bucket = 'Held' AND direction = 'DEBIT') OR "
            "(entry_type = 'Fee' AND balance_bucket = 'Held' AND direction = 'DEBIT') OR "
            "(entry_type = 'Commission' AND balance_bucket = 'Available' AND direction = 'CREDIT') OR "
            "(entry_type = 'Refund' AND balance_bucket = 'Available' AND direction = 'CREDIT')",
            name="ck_ledger_entries_movement_rule",
        ),
        CheckConstraint(
            "(entry_type = 'TopUp' AND payment_id IS NULL) OR "
            "(entry_type IN ('Hold', 'Release', 'FinalCharge', 'Fee', 'Commission', 'Refund') "
            "AND payment_id IS NOT NULL)",
            name="ck_ledger_entries_payment_id",
        ),
    )

    entry_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    wallet_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("wallets.wallet_id"),
        nullable=False,
    )
    payment_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("payments.payment_id"),
        nullable=True,
    )
    entry_type: Mapped[str] = mapped_column(String(20), nullable=False)
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    balance_bucket: Mapped[str] = mapped_column(String(20), nullable=False)
    direction: Mapped[str] = mapped_column(String(10), nullable=False)
    description: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utc_now,
        server_default=func.now(),
    )

    wallet: Mapped[Wallet] = relationship("Wallet", foreign_keys=[wallet_id])
    payment: Mapped[Payment | None] = relationship("Payment", foreign_keys=[payment_id])
