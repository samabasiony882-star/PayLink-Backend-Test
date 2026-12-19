import uuid
from datetime import datetime, timezone
from decimal import Decimal
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Numeric,
    String,
    Uuid,
    func,
    true,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.base import Base


class ProtocolType(StrEnum):
    REST_JSON = "REST_JSON"
    SOAP_XML = "SOAP_XML"
    ASYNC_REST = "ASYNC_REST"
    BATCH_CSV = "BATCH_CSV"


class ServiceCategory(StrEnum):
    ELECTRICITY = "Electricity"
    WATER = "Water"
    MOBILE = "Mobile"
    INTERNET = "Internet"


def _allowed_values_sql(enum_cls: type[StrEnum]) -> str:
    return ", ".join(f"'{member.value}'" for member in enum_cls)


class Biller(Base):
    """SQLAlchemy model for the PayLink `billers` table."""

    __tablename__ = "billers"
    __table_args__ = (
        CheckConstraint(
            f"protocol_type IN ({_allowed_values_sql(ProtocolType)})",
            name="ck_billers_protocol_type",
        ),
    )

    biller_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    code: Mapped[str] = mapped_column(String(50), nullable=False)
    protocol_type: Mapped[str] = mapped_column(String(20), nullable=False)
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default=true(),
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
    )


# Enforces case-insensitive uniqueness at the database level only.
# It does NOT trim whitespace or normalize the stored code value;
# trimming and normalization must happen in the future service layer.
Index("uq_billers_code_lower", func.lower(Biller.code), unique=True)


class BillerService(Base):
    """SQLAlchemy model for the PayLink `biller_services` table."""

    __tablename__ = "biller_services"
    __table_args__ = (
        CheckConstraint(
            f"category IN ({_allowed_values_sql(ServiceCategory)})",
            name="ck_biller_services_category",
        ),
        CheckConstraint(
            "min_amount >= 0",
            name="ck_biller_services_min_amount",
        ),
        CheckConstraint(
            "max_amount >= 0",
            name="ck_biller_services_max_amount",
        ),
        CheckConstraint(
            "max_amount >= min_amount",
            name="ck_biller_services_amount_range",
        ),
    )

    service_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    biller_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("billers.biller_id"),
        nullable=False,
    )
    service_name: Mapped[str] = mapped_column(String(255), nullable=False)
    category: Mapped[str] = mapped_column(String(20), nullable=False)
    required_input_fields: Mapped[dict[str, Any]] = mapped_column(
        JSON().with_variant(JSONB(), "postgresql"),
        nullable=False,
    )
    min_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    max_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    supports_live_inquiry: Mapped[bool] = mapped_column(Boolean, nullable=False)
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default=true(),
    )
