import uuid

import pytest

from app.modules.notifications.exceptions import NotificationProviderNotConfiguredError
from app.modules.notifications.models import NotificationChannel
from app.modules.notifications.providers import (
    MockNotificationProvider,
    NotificationMessage,
    NotificationProvider,
    NotificationProviderRegistry,
    build_mock_provider_registry,
)


def _message(channel=NotificationChannel.SMS):
    return NotificationMessage(uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), channel, "T", {"a": 1})


@pytest.mark.parametrize("channel", list(NotificationChannel))
def test_mock_provider_is_clearly_identified_as_simulated(channel):
    provider = MockNotificationProvider(channel)
    result = provider.send(_message(channel))
    assert isinstance(provider, NotificationProvider)
    assert provider.is_mock is True
    assert provider.provider_name.startswith("mock-")
    assert result.success is True
    assert result.simulated is True
    assert result.provider_message_id.startswith("mock-")


def test_mock_provider_fail_first_then_succeeds():
    provider = MockNotificationProvider(NotificationChannel.SMS, fail_first=2)
    results = [provider.send(_message()).success for _ in range(3)]
    assert results == [False, False, True]
    assert len(provider.sent) == 1


def test_mock_failures_are_also_marked_simulated():
    result = MockNotificationProvider(NotificationChannel.PUSH, always_fail=True).send(_message())
    assert result.success is False and result.simulated is True and result.error


def test_registry_rejects_duplicate_channel():
    with pytest.raises(ValueError):
        NotificationProviderRegistry(
            [MockNotificationProvider(NotificationChannel.SMS), MockNotificationProvider(NotificationChannel.SMS)]
        )


def test_registry_missing_channel_raises():
    registry = NotificationProviderRegistry([MockNotificationProvider(NotificationChannel.SMS)])
    with pytest.raises(NotificationProviderNotConfiguredError):
        registry.get(NotificationChannel.EMAIL)


def test_default_mock_registry_covers_every_channel():
    registry = build_mock_provider_registry()
    for channel in NotificationChannel:
        assert registry.get(channel).is_mock is True
