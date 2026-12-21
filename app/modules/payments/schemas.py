from datetime import datetime
from decimal import Decimal
from uuid import UUID
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, field_validator

class PaymentCreate(BaseModel):
    service_id: UUID
    account_identifier: str = Field(min_length=1, max_length=100)
    bill_amount: Decimal = Field(gt=0, max_digits=12, decimal_places=2)
    idempotency_key: str = Field(min_length=1, max_length=255)
    agent_id: UUID | None = None
    customer_id: UUID | None = None

class PaymentRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    payment_id: UUID
    reference_number: str
    customer_id: UUID
    agent_id: UUID | None
    service_id: UUID
    account_identifier: str
    bill_amount: Decimal
    service_fee: Decimal
    total_amount: Decimal
    current_state: str
    retry_count: int
    created_at: datetime

class RefundCreate(BaseModel):
    refund_amount: Decimal = Field(gt=0, max_digits=12, decimal_places=2)
    reason: str = Field(min_length=3, max_length=1000)

class RefundReview(BaseModel):
    decision: str = Field(pattern=r"^(Approved|Rejected)$")
    reason: str = Field(min_length=3, max_length=1000)

class RefundRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    refund_id: UUID
    payment_id: UUID
    requested_by_user_id: UUID
    reviewed_by_support_id: UUID | None
    refund_amount: Decimal
    status: str
    reason: str | None
    created_at: datetime
    resolved_at: datetime | None

class PaymentStateResult(BaseModel):
    payment_id: UUID
    current_state: str
    message: str


class PaymentResolveRequest(BaseModel):
    """Support/Admin decision for a payment with an ambiguous biller result."""

    result: Literal["Completed", "Failed"]
    reason: str = Field(min_length=3, max_length=1000)

    @field_validator("reason")
    @classmethod
    def normalize_reason(cls, value: str) -> str:
        value = value.strip()
        if len(value) < 3:
            raise ValueError("A reconciliation reason of at least 3 characters is required.")
        return value
