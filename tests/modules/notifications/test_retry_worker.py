from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from app.modules.notifications.models import (
    NotificationStatus,
    NotificationChannel,
)
from app.modules.notifications.providers import NotificationProviderRegistry
from app.modules.notifications.services import DEFAULT_MAX_RETRIES
from app.workers.retry_worker import run_due_notification_retries


FIXED_NOW = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)
RETRY_DELAY = timedelta(seconds=60)


def _mark_failed(session, notification, *, now, age, retry_count=0):
    notification.status = NotificationStatus.FAILED.value
    notification.retry_count = retry_count
    notification.last_attempt_at = now - age
    session.commit()
    return notification


def _run_worker(engine, mocks, *, now=FIXED_NOW, retry_delay=RETRY_DELAY):
    registry = NotificationProviderRegistry(mocks.values())

    return run_due_notification_retries(
        session_factory=lambda: Session(engine),
        providers=registry,
        now=now,
        retry_delay=retry_delay,
        batch_size=50,
    )


def test_worker_retries_old_failed_notification(
    engine, session, create, mocks
):
    notification = create(channel=NotificationChannel.SMS)

    _mark_failed(
        session,
        notification,
        now=FIXED_NOW,
        age=timedelta(minutes=5),
    )

    processed = _run_worker(engine, mocks)

    session.refresh(notification)

    assert processed == 1
    assert notification.status == NotificationStatus.DELIVERED.value
    assert notification.retry_count == 1
    assert len(mocks[NotificationChannel.SMS].sent) == 1


def test_worker_does_not_retry_notification_before_delay(
    engine, session, create, mocks
):
    notification = create(channel=NotificationChannel.SMS)

    _mark_failed(
        session,
        notification,
        now=FIXED_NOW,
        age=timedelta(seconds=30),
    )

    processed = _run_worker(engine, mocks)

    session.refresh(notification)

    assert processed == 0
    assert notification.status == NotificationStatus.FAILED.value
    assert notification.retry_count == 0
    assert len(mocks[NotificationChannel.SMS].sent) == 0


def test_worker_does_not_retry_after_maximum_retries(
    engine, session, create, mocks
):
    notification = create(channel=NotificationChannel.SMS)

    _mark_failed(
        session,
        notification,
        now=FIXED_NOW,
        age=timedelta(minutes=5),
        retry_count=DEFAULT_MAX_RETRIES,
    )

    processed = _run_worker(engine, mocks)

    session.refresh(notification)

    assert processed == 0
    assert notification.status == NotificationStatus.FAILED.value
    assert notification.retry_count == DEFAULT_MAX_RETRIES
    assert len(mocks[NotificationChannel.SMS].sent) == 0


def test_worker_does_not_process_same_notification_twice(
    engine, session, create, mocks
):
    notification = create(channel=NotificationChannel.SMS)

    _mark_failed(
        session,
        notification,
        now=FIXED_NOW,
        age=timedelta(minutes=5),
    )

    first_run = _run_worker(engine, mocks)
    second_run = _run_worker(engine, mocks)

    session.refresh(notification)

    assert first_run == 1
    assert second_run == 0
    assert notification.status == NotificationStatus.DELIVERED.value
    assert len(mocks[NotificationChannel.SMS].sent) == 1


def test_worker_keeps_notification_failed_when_provider_is_missing(
    engine, session, create
):
    notification = create(channel=NotificationChannel.SMS)

    _mark_failed(
        session,
        notification,
        now=FIXED_NOW,
        age=timedelta(minutes=5),
    )

    processed = run_due_notification_retries(
        session_factory=lambda: Session(engine),
        providers=NotificationProviderRegistry([]),
        now=FIXED_NOW,
        retry_delay=RETRY_DELAY,
    )

    session.refresh(notification)

    assert processed == 0
    assert notification.status == NotificationStatus.FAILED.value
    assert notification.retry_count == 0