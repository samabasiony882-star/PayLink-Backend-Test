"""Adapter connecting Payment outcomes to the existing Notifications module.

The Notifications module itself is intentionally untouched. This adapter is
owned by the integration layer and can later receive a real provider registry.
Current providers are explicit MOCK providers; no external SMS or Push message
is sent until real providers are configured.
"""
from __future__ import annotations

import logging
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.modules.notifications.models import NotificationChannel
from app.modules.notifications.providers import (
    NotificationProviderRegistry,
    build_configured_provider_registry,
)
from app.modules.notifications.services import NotificationService
from app.modules.payments.models import (
    Payment,
    PaymentState,
    PaymentStateHistory,
)

logger = logging.getLogger(__name__)


class PaymentNotificationsAdapter:
    """Create customer notifications for terminal or ambiguous payment results."""

    def __init__(
        self,
        session: Session,
        providers: NotificationProviderRegistry | None = None,
    ) -> None:
        self._session = session
        self._providers = providers or build_configured_provider_registry()

    def notify_payment_outcome(self, payment: Payment) -> None:
        templates = {
            PaymentState.COMPLETED.value: "PAYMENT_COMPLETED",
            PaymentState.FAILED.value: "PAYMENT_FAILED",
            PaymentState.UNKNOWN.value: "PAYMENT_PROCESSING",
        }
        template_code = templates.get(payment.current_state)
        if template_code is None:
            return

        rejection_reason = None

        if payment.current_state == PaymentState.FAILED.value:
            history = self._session.scalar(
                select(PaymentStateHistory)
                .where(
                    PaymentStateHistory.payment_id == payment.payment_id,
                    PaymentStateHistory.to_state == PaymentState.FAILED.value,
                )
                .order_by(PaymentStateHistory.transitioned_at.desc())
                .limit(1)
            )

            if history is not None:
                rejection_reason = history.reason

        payload = {
            "reference_number": payment.reference_number,
            "bill_amount": format(Decimal(payment.bill_amount), ".2f"),
            "service_fee": format(Decimal(payment.service_fee), ".2f"),
            "total_amount": format(Decimal(payment.total_amount), ".2f"),
            "status": payment.current_state,
        }

        if rejection_reason:
            payload["reason"] = rejection_reason

        service = NotificationService(self._session, self._providers)
        for channel in (NotificationChannel.SMS, NotificationChannel.PUSH):
            try:
                # Isolate each channel in a savepoint. Notification failures must
                # not roll back the Payment or the other channel's notification.
                with self._session.begin_nested():
                    service.send_notification(
                        user_id=payment.customer_id,
                        payment_id=payment.payment_id,
                        channel=channel,
                        template_code=template_code,
                        payload=payload,
                    )
            except Exception:
                logger.exception(
                    "Could not create %s notification for payment %s",
                    channel.value,
                    payment.payment_id,
                )
