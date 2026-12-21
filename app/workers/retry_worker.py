
"""Unified background worker for payment and notification retries."""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.core.database import SessionLocal
from app.integrations.biller_adapter import build_biller_adapter_from_env
from app.modules.notifications.exceptions import (
    NotificationProviderNotConfiguredError,
)
from app.modules.notifications.models import Notification, NotificationStatus
from app.modules.notifications.providers import (
    NotificationProviderRegistry,
    build_configured_provider_registry,
)
from app.modules.notifications.services import (
    DEFAULT_MAX_RETRIES,
    NotificationService,
)
from app.modules.payments.retry_worker import run_due_status_inquiries
from app.modules.payments.services import BillerAdapter

logger = logging.getLogger(__name__)

SessionFactory = Callable[[], Session]

DEFAULT_POLL_INTERVAL_SECONDS = 5
DEFAULT_BATCH_SIZE = 50
DEFAULT_NOTIFICATION_RETRY_DELAY_SECONDS = 60


@dataclass(frozen=True)
class RetryCycleResult:
    payment_retries: int
    notification_retries: int


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def process_due_notification(
    session: Session,
    notification_id,
    providers: NotificationProviderRegistry,
    *,
    now: datetime,
    retry_delay: timedelta,
    max_retries: int = DEFAULT_MAX_RETRIES,
) -> bool:
    """Process one due notification under a PostgreSQL row lock."""

    cutoff = now - retry_delay

    notification = session.scalar(
        select(Notification)
        .where(
            Notification.notification_id == notification_id,
            Notification.status == NotificationStatus.FAILED.value,
            Notification.retry_count < max_retries,
            or_(
                Notification.last_attempt_at.is_(None),
                Notification.last_attempt_at <= cutoff,
            ),
        )
        .with_for_update(skip_locked=True)
    )

    if notification is None:
        return False

    service = NotificationService(
        session,
        providers,
        max_retries=max_retries,
        retry_delay=retry_delay,
        clock=lambda: now,
    )

    service.retry(notification.notification_id)
    session.flush()
    return True


def run_due_notification_retries(
    *,
    session_factory: SessionFactory = SessionLocal,
    providers: NotificationProviderRegistry | None = None,
    now: datetime | None = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
    retry_delay: timedelta = timedelta(
        seconds=DEFAULT_NOTIFICATION_RETRY_DELAY_SECONDS
    ),
) -> int:
    """Process due Failed notifications in independent transactions."""

    if batch_size < 1:
        raise ValueError("batch_size must be at least 1.")

    if retry_delay.total_seconds() < 0:
        raise ValueError("retry_delay must not be negative.")

    current_time = now or _utc_now()
    cutoff = current_time - retry_delay
    registry = providers or build_configured_provider_registry()

    with session_factory() as scan_session:
        notification_ids = list(
            scan_session.scalars(
                select(Notification.notification_id)
                .where(
                    Notification.status == NotificationStatus.FAILED.value,
                    Notification.retry_count < DEFAULT_MAX_RETRIES,
                    or_(
                        Notification.last_attempt_at.is_(None),
                        Notification.last_attempt_at <= cutoff,
                    ),
                )
                .order_by(
                    Notification.last_attempt_at.asc().nulls_first()
                )
                .limit(batch_size)
            ).all()
        )

    processed = 0

    for notification_id in notification_ids:
        with session_factory() as session:
            try:
                was_processed = process_due_notification(
                    session,
                    notification_id,
                    registry,
                    now=current_time,
                    retry_delay=retry_delay,
                )

                if was_processed:
                    session.commit()
                    processed += 1
                else:
                    session.rollback()

            except NotificationProviderNotConfiguredError:
                session.rollback()
                logger.warning(
                    "No provider configured for notification %s",
                    notification_id,
                )

            except Exception:
                session.rollback()
                logger.exception(
                    "Notification retry failed for %s",
                    notification_id,
                )

    return processed


def run_retry_cycle(
    *,
    session_factory: SessionFactory = SessionLocal,
    payment_adapter: BillerAdapter | None = None,
    notification_providers: NotificationProviderRegistry | None = None,
    now: datetime | None = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
    notification_retry_delay: timedelta = timedelta(
        seconds=DEFAULT_NOTIFICATION_RETRY_DELAY_SECONDS
    ),
) -> RetryCycleResult:
    """Run one cycle of payment and notification retries."""

    current_time = now or _utc_now()

    payment_count = run_due_status_inquiries(
        session_factory=session_factory,
        adapter=payment_adapter,
        now=current_time,
        batch_size=batch_size,
    )

    notification_count = run_due_notification_retries(
        session_factory=session_factory,
        providers=notification_providers,
        now=current_time,
        batch_size=batch_size,
        retry_delay=notification_retry_delay,
    )

    return RetryCycleResult(
        payment_retries=payment_count,
        notification_retries=notification_count,
    )


def _positive_int_env(name: str, default: int) -> int:
    raw = os.getenv(name)

    if raw is None:
        return default

    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer.") from exc

    if value < 1:
        raise ValueError(f"{name} must be at least 1.")

    return value


def run_worker_forever() -> None:
    """Start the standalone PayLink retry worker."""

    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    poll_interval = _positive_int_env(
        "PAYLINK_WORKER_POLL_INTERVAL_SECONDS",
        DEFAULT_POLL_INTERVAL_SECONDS,
    )
    batch_size = _positive_int_env(
        "PAYLINK_WORKER_BATCH_SIZE",
        DEFAULT_BATCH_SIZE,
    )
    notification_delay = _positive_int_env(
        "PAYLINK_NOTIFICATION_RETRY_DELAY_SECONDS",
        DEFAULT_NOTIFICATION_RETRY_DELAY_SECONDS,
    )

    adapter = build_biller_adapter_from_env()
    providers = build_configured_provider_registry()

    logger.info("PayLink unified retry worker started.")
    logger.warning(
        "Notification providers are MOCK. No real SMS or Push messages are sent."
    )

    try:
        while True:
            try:
                result = run_retry_cycle(
                    payment_adapter=adapter,
                    notification_providers=providers,
                    batch_size=batch_size,
                    notification_retry_delay=timedelta(
                        seconds=notification_delay
                    ),
                )

                if result.payment_retries or result.notification_retries:
                    logger.info(
                        "Retry cycle completed: payments=%s notifications=%s",
                        result.payment_retries,
                        result.notification_retries,
                    )

            except Exception:
                logger.exception("Retry worker cycle failed.")

            time.sleep(poll_interval)

    finally:
        close = getattr(adapter, "close", None)
        if callable(close):
            close()

        logger.info("PayLink retry worker stopped.")


if __name__ == "__main__":
    try:
        run_worker_forever()
    except KeyboardInterrupt:
        logger.info("Worker interrupted by user.")
