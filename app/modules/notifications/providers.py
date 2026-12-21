"""Notification delivery providers (dependency-injected into the service).

IMPORTANT: Only *mock* providers exist in this project. They never contact an
SMS gateway, mail server or push service. Every result they produce carries
``simulated=True`` and a ``mock-`` provider name so nothing downstream can
mistake a simulated delivery for a real one. No credentials are defined here;
a real provider must be supplied by the integrating team.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from app.modules.notifications.exceptions import NotificationProviderNotConfiguredError
from app.modules.notifications.models import NotificationChannel

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class NotificationMessage:
    """What a provider receives for one delivery attempt."""

    notification_id: uuid.UUID
    user_id: uuid.UUID
    payment_id: uuid.UUID
    channel: NotificationChannel
    template_code: str
    payload: dict[str, Any]
    recipient_phone_number: str | None = None
    firebase_installation_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class DeliveryResult:
    """Outcome of one provider call. ``simulated`` is True for mock providers."""

    success: bool
    provider_name: str
    simulated: bool
    provider_message_id: str | None = None
    error: str | None = None
    invalid_fids: tuple[str, ...] = ()


@runtime_checkable
class NotificationProvider(Protocol):
    """Contract every delivery provider (mock or real) must satisfy."""

    channel: NotificationChannel
    provider_name: str
    is_mock: bool

    def send(self, message: NotificationMessage) -> DeliveryResult: ...


class MockNotificationProvider:
    """Simulated provider for the academic demo. Sends nothing anywhere.

    ``fail_first`` makes the first N calls fail, then succeed.
    ``always_fail`` makes every call fail.
    ``raise_error`` makes every call raise (to exercise provider crashes).
    Delivered messages are kept in ``sent`` for inspection by tests/demos.
    """

    is_mock = True

    def __init__(
        self,
        channel: NotificationChannel,
        *,
        fail_first: int = 0,
        always_fail: bool = False,
        raise_error: bool = False,
    ) -> None:
        if fail_first < 0:
            raise ValueError("fail_first must be >= 0")
        self.channel = NotificationChannel(channel)
        self.provider_name = f"mock-{self.channel.value.lower()}"
        self._fail_first = fail_first
        self._always_fail = always_fail
        self._raise_error = raise_error
        self.calls = 0
        self.sent: list[NotificationMessage] = []

    def send(self, message: NotificationMessage) -> DeliveryResult:
        self.calls += 1
        if self._raise_error:
            raise RuntimeError(f"{self.provider_name} simulated crash")
        if self._always_fail or self.calls <= self._fail_first:
            logger.info("[MOCK] %s simulated failure for %s", self.provider_name, message.notification_id)
            return DeliveryResult(
                success=False,
                provider_name=self.provider_name,
                simulated=True,
                error=f"{self.provider_name} simulated failure",
            )
        self.sent.append(message)
        logger.info("[MOCK] %s simulated delivery for %s (nothing was sent)", self.provider_name, message.notification_id)
        return DeliveryResult(
            success=True,
            provider_name=self.provider_name,
            simulated=True,
            provider_message_id=f"mock-{uuid.uuid4()}",
        )


class NotificationProviderRegistry:
    """Maps each channel to exactly one injected provider."""

    def __init__(self, providers: Iterable[NotificationProvider]) -> None:
        self._providers: dict[NotificationChannel, NotificationProvider] = {}
        for provider in providers:
            channel = NotificationChannel(provider.channel)
            if channel in self._providers:
                raise ValueError(f"Duplicate provider for channel {channel.value}")
            self._providers[channel] = provider

    def get(self, channel: NotificationChannel) -> NotificationProvider:
        try:
            return self._providers[NotificationChannel(channel)]
        except KeyError:
            raise NotificationProviderNotConfiguredError(channel) from None


def build_mock_provider_registry() -> NotificationProviderRegistry:
    """Registry with one always-succeeding mock provider per channel (demo wiring)."""
    return NotificationProviderRegistry(MockNotificationProvider(channel) for channel in NotificationChannel)

def build_configured_provider_registry() -> NotificationProviderRegistry:
    """Build real or mock providers from environment configuration."""

    import os

    sms_mode = os.getenv("PAYLINK_SMS_PROVIDER", "mock").strip().lower()
    push_mode = os.getenv("PAYLINK_PUSH_PROVIDER", "mock").strip().lower()

    providers = []

    if sms_mode == "mock":
        providers.append(MockNotificationProvider(NotificationChannel.SMS))

    elif sms_mode == "twilio":
        from app.modules.notifications.real_providers import TwilioSMSProvider

        providers.append(
            TwilioSMSProvider(
                account_sid=os.environ["TWILIO_ACCOUNT_SID"],
                auth_token=os.environ["TWILIO_AUTH_TOKEN"],
                from_number=os.getenv("TWILIO_FROM_NUMBER") or None,
                messaging_service_sid=(
                    os.getenv("TWILIO_MESSAGING_SERVICE_SID") or None
                ),
            )
        )
    else:
        raise ValueError("PAYLINK_SMS_PROVIDER must be mock or twilio.")

    if push_mode == "mock":
        providers.append(MockNotificationProvider(NotificationChannel.PUSH))

    elif push_mode == "firebase":
        from app.modules.notifications.real_providers import FirebasePushProvider

        providers.append(
            FirebasePushProvider(
                service_account_file=os.environ["FIREBASE_SERVICE_ACCOUNT_FILE"],
                project_id=os.getenv("FIREBASE_PROJECT_ID") or None,
            )
        )
    else:
        raise ValueError("PAYLINK_PUSH_PROVIDER must be mock or firebase.")

    # Email remains simulated until a separate email provider is integrated.
    providers.append(MockNotificationProvider(NotificationChannel.EMAIL))

    return NotificationProviderRegistry(providers)