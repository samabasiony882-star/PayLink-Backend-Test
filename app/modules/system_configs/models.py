import uuid
from datetime import datetime, timezone
from enum import StrEnum

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, String, Text, Uuid, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.base import Base
from app.modules.users.models import User


class ConfigDataType(StrEnum):
    DECIMAL = "Decimal"
    INTEGER = "Integer"
    BOOLEAN = "Boolean"
    DATE = "Date"
    STRING = "String"


def _allowed_values_sql(enum_cls: type[StrEnum]) -> str:
    return ", ".join(f"'{member.value}'" for member in enum_cls)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class SystemConfig(Base):
    """SQLAlchemy model for the PayLink `system_configs` table."""

    __tablename__ = "system_configs"
    __table_args__ = (
        CheckConstraint(
            f"data_type IN ({_allowed_values_sql(ConfigDataType)})",
            name="ck_system_configs_data_type",
        ),
    )

    config_key: Mapped[str] = mapped_column(
        String(100),
        primary_key=True,
    )
    config_value: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
    )
    data_type: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
    )
    description: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )
    updated_by_admin_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.user_id"),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utc_now,
        onupdate=_utc_now,
        server_default=func.now(),
    )

    updated_by_admin: Mapped[User] = relationship(
        "User", foreign_keys=[updated_by_admin_id]
    )
