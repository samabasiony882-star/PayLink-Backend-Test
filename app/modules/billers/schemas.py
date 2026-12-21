import re
from decimal import Decimal
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.modules.billers.models import ProtocolType, ServiceCategory


class BillerCreate(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    code: str = Field(min_length=1, max_length=50)
    protocol_type: ProtocolType

    @field_validator("name")
    @classmethod
    def normalize_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Biller name cannot be blank.")
        return value

    @field_validator("code")
    @classmethod
    def normalize_code(cls, value: str) -> str:
        value = value.strip().upper()
        if not value:
            raise ValueError("Biller code cannot be blank.")
        if not re.fullmatch(r"[A-Z0-9][A-Z0-9_-]{0,49}", value):
            raise ValueError("Biller code may contain only letters, numbers, '_' and '-'.")
        return value


class BillerUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    code: str | None = Field(default=None, min_length=1, max_length=50)
    protocol_type: ProtocolType | None = None
    is_active: bool | None = None

    @field_validator("name")
    @classmethod
    def normalize_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if not value:
            raise ValueError("Biller name cannot be blank.")
        return value

    @field_validator("code")
    @classmethod
    def normalize_code(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip().upper()
        if not value or not re.fullmatch(r"[A-Z0-9][A-Z0-9_-]{0,49}", value):
            raise ValueError("Biller code may contain only letters, numbers, '_' and '-'.")
        return value

    @model_validator(mode="after")
    def require_change(self) -> "BillerUpdate":
        if not self.model_fields_set:
            raise ValueError("At least one field must be provided.")
        if any(getattr(self, field) is None for field in self.model_fields_set):
            raise ValueError("Updated fields cannot be null.")
        return self


class BillerRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    biller_id: UUID
    name: str
    code: str
    protocol_type: ProtocolType
    is_active: bool


class BillerServiceCreate(BaseModel):
    service_name: str = Field(min_length=1, max_length=255)
    category: ServiceCategory
    required_input_fields: dict[str, Any] = Field(min_length=1)
    min_amount: Decimal = Field(ge=Decimal("0"), max_digits=12, decimal_places=2)
    max_amount: Decimal = Field(gt=Decimal("0"), max_digits=12, decimal_places=2)
    supports_live_inquiry: bool

    @field_validator("service_name")
    @classmethod
    def normalize_service_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Service name cannot be blank.")
        return value

    @field_validator("required_input_fields")
    @classmethod
    def validate_input_fields(cls, value: dict[str, Any]) -> dict[str, Any]:
        if not value:
            raise ValueError("At least one required input field must be defined.")
        for key in value:
            if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,49}", key):
                raise ValueError(f"Invalid input field name: {key}")
        return value

    @model_validator(mode="after")
    def validate_amount_range(self) -> "BillerServiceCreate":
        if self.max_amount < self.min_amount:
            raise ValueError("max_amount must be greater than or equal to min_amount.")
        return self


class BillerServiceUpdate(BaseModel):
    service_name: str | None = Field(default=None, min_length=1, max_length=255)
    category: ServiceCategory | None = None
    required_input_fields: dict[str, Any] | None = None
    min_amount: Decimal | None = Field(default=None, ge=Decimal("0"), max_digits=12, decimal_places=2)
    max_amount: Decimal | None = Field(default=None, gt=Decimal("0"), max_digits=12, decimal_places=2)
    supports_live_inquiry: bool | None = None
    is_active: bool | None = None

    @field_validator("service_name")
    @classmethod
    def normalize_service_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if not value:
            raise ValueError("Service name cannot be blank.")
        return value

    @field_validator("required_input_fields")
    @classmethod
    def validate_input_fields(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        if value is None:
            return None
        if not value:
            raise ValueError("At least one required input field must be defined.")
        for key in value:
            if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,49}", key):
                raise ValueError(f"Invalid input field name: {key}")
        return value

    @model_validator(mode="after")
    def require_change(self) -> "BillerServiceUpdate":
        if not self.model_fields_set:
            raise ValueError("At least one field must be provided.")
        if any(getattr(self, field) is None for field in self.model_fields_set):
            raise ValueError("Updated fields cannot be null.")
        return self


class BillerServiceRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    service_id: UUID
    biller_id: UUID
    service_name: str
    category: ServiceCategory
    required_input_fields: dict[str, Any]
    min_amount: Decimal
    max_amount: Decimal
    supports_live_inquiry: bool
    is_active: bool


class BillerCatalogRead(BillerRead):
    services: list[BillerServiceRead] = Field(default_factory=list)
