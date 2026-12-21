"""Domain exceptions for the Notifications module.

Services raise these; routers translate them to HTTP responses. Nothing here
depends on FastAPI so other modules (e.g. Payments) can catch them directly.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable


class NotificationError(Exception):
    """Base class for all Notifications module errors."""

    code = "notification_error"

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class NotificationNotFoundError(NotificationError):
    code = "notification_not_found"

    def __init__(self, notification_id: uuid.UUID) -> None:
        super().__init__(f"Notification {notification_id} was not found.")
        self.notification_id = notification_id


class NotificationUserNotFoundError(NotificationError):
    code = "notification_user_not_found"

    def __init__(self, user_id: uuid.UUID) -> None:
        super().__init__(f"User {user_id} does not exist.")
        self.user_id = user_id


class NotificationPaymentNotFoundError(NotificationError):
    code = "notification_payment_not_found"

    def __init__(self, payment_id: uuid.UUID) -> None:
        super().__init__(f"Payment {payment_id} does not exist.")
        self.payment_id = payment_id


class InvalidNotificationChannelError(NotificationError):
    code = "invalid_notification_channel"

    def __init__(self, value: object, allowed: Iterable[str]) -> None:
        self.value = value
        self.allowed = tuple(allowed)
        super().__init__(
            f"Unsupported notification channel {value!r}. "
            f"Allowed channels: {', '.join(self.allowed)}."
        )


class InvalidNotificationPayloadError(NotificationError):
    code = "invalid_notification_payload"


class InvalidNotificationQueryError(NotificationError):
    code = "invalid_notification_query"


class InvalidNotificationStatusTransitionError(NotificationError):
    code = "invalid_notification_status_transition"

    def __init__(
        self,
        current: object,
        target: object,
        reason: str | None = None,
    ) -> None:
        self.current = current
        self.target = target
        message = f"Notification status transition {current} -> {target} is not allowed."
        if reason:
            message = f"{message} {reason}"
        super().__init__(message)


class NotificationProviderNotConfiguredError(NotificationError):
    code = "notification_provider_not_configured"

    def __init__(self, channel: object) -> None:
        self.channel = channel
        super().__init__(f"No notification provider is configured for channel {channel}.")
