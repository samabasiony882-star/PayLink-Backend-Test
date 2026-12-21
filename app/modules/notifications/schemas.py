"""Pydantic schemas for the Notifications API (Pydantic v2)."""

from __future__ import annotations

import json
import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.modules.notifications.models import NotificationChannel, NotificationStatus


class NotificationCreate(BaseModel):
    """Request body for creating a notification (internal/system use)."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    user_id: uuid.UUID
    payment_id: uuid.UUID
    channel: NotificationChannel
    template_code: str = Field(min_length=1, max_length=100)
    payload: dict[str, Any] = Field(min_length=1)


class NotificationRead(BaseModel):
    """A stored notification. ``payload`` is decoded from its stored JSON text."""

    model_config = ConfigDict(from_attributes=True)

    notification_id: uuid.UUID
    user_id: uuid.UUID
    payment_id: uuid.UUID
    channel: NotificationChannel
    template_code: str
    payload: dict[str, Any]
    status: NotificationStatus
    retry_count: int
    created_at: datetime
    last_attempt_at: datetime | None

    @field_validator("payload", mode="before")
    @classmethod
    def _decode_payload(cls, value: Any) -> Any:
        if isinstance(value, str):
            return json.loads(value)
        return value


class NotificationHistoryResponse(BaseModel):
    items: list[NotificationRead]
    total: int
    limit: int
    offset: int


class DeliveryOutcomeRead(BaseModel):
    """Result of a delivery or retry call.

    ``simulated`` is True when only a mock provider was used: the status may be
    ``Delivered`` but NO real message left the system. ``note`` says so.
    """

    notification: NotificationRead
    attempted: bool
    success: bool
    provider_name: str | None
    simulated: bool
    error: str | None
    note: str
