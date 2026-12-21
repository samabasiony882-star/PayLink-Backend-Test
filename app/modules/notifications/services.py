"""Notification business logic.

Transaction ownership: this module never finalizes or rolls back a database
transaction. It only ``add``s and ``flush``es, so the caller (router, Payments
module, scheduler) decides when to finalize or roll back.

Retry semantics (FR-23 / A-26): the first attempt is not a retry. A failed
attempt leaves the notification ``Failed``; each later call to ``retry`` bumps
``retry_count``. When a retry fails and ``retry_count`` reaches ``max_retries``
the notification becomes ``Undelivered``. With the default of 3 that is
4 attempts in total. Notification outcomes never touch Payments or Wallets
(FR-23.4); this module does not import or modify them beyond read-only
existence checks.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.modules.notifications.exceptions import (
    InvalidNotificationChannelError,
    InvalidNotificationPayloadError,
    InvalidNotificationQueryError,
    InvalidNotificationStatusTransitionError,
    NotificationNotFoundError,
    NotificationPaymentNotFoundError,
    NotificationProviderNotConfiguredError,
    NotificationUserNotFoundError,
)
from app.modules.notifications.models import (
    Notification,
    NotificationChannel,
    NotificationStatus,
)
from app.modules.notifications.providers import (
    DeliveryResult,
    NotificationMessage,
    NotificationProviderRegistry,
)
from app.modules.payments.models import Payment
from app.modules.users.models import User, UserDevice

logger = logging.getLogger(__name__)

# FR-23.1 / A-26: three retries after the first attempt. Overridable per service.
DEFAULT_MAX_RETRIES = 3
# Technical safeguard against oversized request bodies, not a business rule.
DEFAULT_MAX_PAYLOAD_CHARS = 10_000
MAX_PAGE_SIZE = 100
TEMPLATE_CODE_MAX_LENGTH = 100  # matches the model's String(100)

S = NotificationStatus
ALLOWED_TRANSITIONS: Mapping[NotificationStatus, frozenset[NotificationStatus]] = {
    # Pending -> Undelivered is only reachable when max_retries == 0.
    S.PENDING: frozenset({S.DELIVERED, S.FAILED, S.UNDELIVERED}),
    # Failed -> Failed is a retry that failed but still has retries left.
    S.FAILED: frozenset({S.DELIVERED, S.FAILED, S.UNDELIVERED}),
    S.DELIVERED: frozenset(),
    S.UNDELIVERED: frozenset(),
}


def validate_status_transition(
    current: NotificationStatus, target: NotificationStatus
) -> None:
    """Raise if ``current -> target`` is not an allowed transition."""
    if target not in ALLOWED_TRANSITIONS[current]:
        raise InvalidNotificationStatusTransitionError(current.value, target.value)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class DeliveryOutcome:
    notification: Notification
    attempted: bool
    success: bool
    provider_name: str | None
    simulated: bool
    error: str | None = None

    @property
    def note(self) -> str:
        if not self.attempted:
            return "No delivery attempt was made."
        if self.simulated:
            return (
                "SIMULATED: a mock provider handled this attempt; "
                "no real SMS, email or push message was sent."
            )
        return "Handled by a real provider."


@dataclass(frozen=True)
class NotificationPage:
    items: list[Notification]
    total: int
    limit: int
    offset: int


class NotificationService:
    def __init__(
        self,
        session: Session,
        providers: NotificationProviderRegistry,
        *,
        max_retries: int = DEFAULT_MAX_RETRIES,
        retry_delay: timedelta | None = None,
        max_payload_chars: int = DEFAULT_MAX_PAYLOAD_CHARS,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        if max_retries < 0:
            raise ValueError("max_retries must be >= 0")
        if max_payload_chars < 1:
            raise ValueError("max_payload_chars must be >= 1")
        self._session = session
        self._providers = providers
        self._max_retries = max_retries
        self._retry_delay = retry_delay
        self._max_payload_chars = max_payload_chars
        self._clock = clock

    # ------------------------------------------------------------------ create

    def create_notification(
        self,
        *,
        user_id: uuid.UUID,
        payment_id: uuid.UUID,
        channel: NotificationChannel | str,
        template_code: str,
        payload: Mapping[str, Any],
    ) -> Notification:
        """Validate and stage a ``Pending`` notification (flushed, not finalized)."""
        parsed_channel = self._parse_channel(channel)
        code = self._validate_template_code(template_code)
        payload_text = self._serialize_payload(payload)

        if self._session.get(User, user_id) is None:
            raise NotificationUserNotFoundError(user_id)
        if self._session.get(Payment, payment_id) is None:
            raise NotificationPaymentNotFoundError(payment_id)

        notification = Notification(
            user_id=user_id,
            payment_id=payment_id,
            channel=parsed_channel.value,
            template_code=code,
            payload=payload_text,
            status=NotificationStatus.PENDING.value,
            retry_count=0,
        )
        self._session.add(notification)
        self._session.flush()
        return notification

    def send_notification(self, **kwargs: Any) -> DeliveryOutcome:
        """Create a notification and make its first delivery attempt."""
        notification = self.create_notification(**kwargs)
        return self.deliver(notification.notification_id)

    # -------------------------------------------------------------------- read

    def get_notification(self, notification_id: uuid.UUID) -> Notification:
        notification = self._session.get(Notification, notification_id)
        if notification is None:
            raise NotificationNotFoundError(notification_id)
        return notification

    def get_user_notification(
        self, user_id: uuid.UUID, notification_id: uuid.UUID
    ) -> Notification:
        """Return a notification only if it belongs to ``user_id``.

        A notification owned by someone else is reported as not found so its
        existence is not leaked.
        """
        notification = self.get_notification(notification_id)
        if notification.user_id != user_id:
            raise NotificationNotFoundError(notification_id)
        return notification

    def list_user_notifications(
        self,
        user_id: uuid.UUID,
        *,
        status: NotificationStatus | None = None,
        channel: NotificationChannel | None = None,
        payment_id: uuid.UUID | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> NotificationPage:
        """Notification history for one user, newest first."""
        if not 1 <= limit <= MAX_PAGE_SIZE:
            raise InvalidNotificationQueryError(f"limit must be between 1 and {MAX_PAGE_SIZE}.")
        if offset < 0:
            raise InvalidNotificationQueryError("offset must be >= 0.")

        stmt = select(Notification).where(Notification.user_id == user_id)
        if status is not None:
            stmt = stmt.where(Notification.status == NotificationStatus(status).value)
        if channel is not None:
            stmt = stmt.where(Notification.channel == NotificationChannel(channel).value)
        if payment_id is not None:
            stmt = stmt.where(Notification.payment_id == payment_id)

        total = self._session.scalar(select(func.count()).select_from(stmt.subquery())) or 0
        items = list(
            self._session.scalars(
                stmt.order_by(Notification.created_at.desc(), Notification.notification_id)
                .limit(limit)
                .offset(offset)
            )
        )
        return NotificationPage(items=items, total=total, limit=limit, offset=offset)

    # ---------------------------------------------------------------- delivery

    def deliver(self, notification_id: uuid.UUID) -> DeliveryOutcome:
        """First delivery attempt. Only valid for ``Pending`` notifications."""
        notification = self._get_for_update(notification_id)
        status = NotificationStatus(notification.status)
        if status is not NotificationStatus.PENDING:
            raise InvalidNotificationStatusTransitionError(
                status.value,
                NotificationStatus.DELIVERED.value,
                "A first delivery attempt requires a Pending notification; "
                "use retry for Failed notifications.",
            )
        return self._attempt(notification, is_retry=False)

    def retry(self, notification_id: uuid.UUID) -> DeliveryOutcome:
        """Retry a ``Failed`` notification.

        If the retry limit is already exhausted (e.g. ``max_retries`` was
        lowered after the notification failed) the notification is finalized as
        ``Undelivered`` without contacting the provider.
        """
        notification = self._get_for_update(notification_id)
        status = NotificationStatus(notification.status)
        if status is not NotificationStatus.FAILED:
            raise InvalidNotificationStatusTransitionError(
                status.value,
                NotificationStatus.DELIVERED.value,
                "Only Failed notifications can be retried.",
            )
        if notification.retry_count >= self._max_retries:
            self._transition(notification, NotificationStatus.UNDELIVERED)
            self._session.flush()
            return DeliveryOutcome(
                notification=notification,
                attempted=False,
                success=False,
                provider_name=None,
                simulated=False,
                error="Retry limit reached; marked Undelivered without a new attempt.",
            )
        return self._attempt(notification, is_retry=True)

    def list_retry_due(self, *, limit: int = 100) -> list[Notification]:
        """Failed notifications whose retry delay (if configured) has elapsed."""
        stmt = select(Notification).where(
            Notification.status == NotificationStatus.FAILED.value,
            Notification.retry_count < self._max_retries,
        )
        if self._retry_delay is not None:
            cutoff = self._clock() - self._retry_delay
            stmt = stmt.where(
                (Notification.last_attempt_at.is_(None))
                | (Notification.last_attempt_at <= cutoff)
            )
        stmt = stmt.order_by(Notification.last_attempt_at.asc().nulls_first()).limit(limit)
        return list(self._session.scalars(stmt))

    def retry_due_notifications(self, *, limit: int = 100) -> list[DeliveryOutcome]:
        """Retry everything that is due. Intended for a scheduler owned by the caller."""
        outcomes: list[DeliveryOutcome] = []
        for notification in self.list_retry_due(limit=limit):
            try:
                outcomes.append(self.retry(notification.notification_id))
            except NotificationProviderNotConfiguredError:
                logger.warning("Skipping retry of %s: no provider configured", notification.notification_id)
        return outcomes

    # ----------------------------------------------------------------- helpers

    def _attempt(
        self,
        notification: Notification,
        *,
        is_retry: bool,
    ) -> DeliveryOutcome:
        result = self._send(notification)

        # Deactivate Firebase installations rejected as unregistered.
        if result.invalid_fids:
            self._session.execute(
                update(UserDevice)
                .where(
                    UserDevice.firebase_installation_id.in_(
                        result.invalid_fids
                    )
                )
                .values(
                    is_active=False,
                    last_seen_at=self._clock(),
                )
            )

        notification.last_attempt_at = self._clock()

        if is_retry:
            notification.retry_count += 1

        if result.success:
            target = NotificationStatus.DELIVERED
        elif notification.retry_count >= self._max_retries:
            target = NotificationStatus.UNDELIVERED
        else:
            target = NotificationStatus.FAILED

        self._transition(notification, target)
        self._session.flush()

        return DeliveryOutcome(
            notification=notification,
            attempted=True,
            success=result.success,
            provider_name=result.provider_name,
            simulated=result.simulated,
            error=result.error,
        )

    def _send(self, notification: Notification) -> DeliveryResult:
        channel = NotificationChannel(notification.channel)
        provider = self._providers.get(channel)
        message = NotificationMessage(
            notification_id=notification.notification_id,
            user_id=notification.user_id,
            payment_id=notification.payment_id,
            channel=channel,
            template_code=notification.template_code,
            payload=json.loads(notification.payload),
        )
        try:
            return provider.send(message)
        except Exception as exc:  # a crashing provider is a failed attempt
            logger.exception("Provider %s raised for notification %s", provider.provider_name, notification.notification_id)
            return DeliveryResult(
                success=False,
                provider_name=provider.provider_name,
                simulated=provider.is_mock,
                error=f"{type(exc).__name__}: {exc}",
            )

    def _transition(self, notification: Notification, target: NotificationStatus) -> None:
        validate_status_transition(NotificationStatus(notification.status), target)
        notification.status = target.value

    def _get_for_update(self, notification_id: uuid.UUID) -> Notification:
        notification = self._session.get(Notification, notification_id, with_for_update=True)
        if notification is None:
            raise NotificationNotFoundError(notification_id)
        return notification

    @staticmethod
    def _parse_channel(value: NotificationChannel | str) -> NotificationChannel:
        allowed = [c.value for c in NotificationChannel]
        if isinstance(value, NotificationChannel):
            return value
        if isinstance(value, str) and value in allowed:
            return NotificationChannel(value)
        raise InvalidNotificationChannelError(value, allowed)

    @staticmethod
    def _validate_template_code(value: str) -> str:
        if not isinstance(value, str) or not value.strip():
            raise InvalidNotificationPayloadError("template_code must be a non-empty string.")
        code = value.strip()
        if len(code) > TEMPLATE_CODE_MAX_LENGTH:
            raise InvalidNotificationPayloadError(
                f"template_code must be at most {TEMPLATE_CODE_MAX_LENGTH} characters."
            )
        return code

    def _serialize_payload(self, payload: Mapping[str, Any]) -> str:
        if not isinstance(payload, Mapping) or not payload:
            raise InvalidNotificationPayloadError("payload must be a non-empty JSON object.")
        if not all(isinstance(key, str) for key in payload):
            raise InvalidNotificationPayloadError("payload keys must be strings.")
        try:
            text = json.dumps(dict(payload), ensure_ascii=False, sort_keys=True, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise InvalidNotificationPayloadError(f"payload is not JSON-serializable: {exc}") from exc
        if len(text) > self._max_payload_chars:
            raise InvalidNotificationPayloadError(
                f"payload exceeds {self._max_payload_chars} characters."
            )
        return text
