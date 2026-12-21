
"""Background worker for retrying Unknown payment status inquiries."""

from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Callable
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.database import SessionLocal
from app.integrations.biller_adapter import build_biller_adapter_from_env
from app.integrations.payment_notifications import PaymentNotificationsAdapter
from app.modules.billers.models import Biller, BillerService
from app.modules.payments.models import Payment, PaymentState
from app.modules.payments.services import (
    BILLER_TIMEOUT_SECONDS,
    BillerAdapter,
    PaymentOutcomeNotifier,
    PaymentService,
)

logger = logging.getLogger(__name__)

FIRST_RETRY_DELAY_MINUTES = 5
SECOND_RETRY_DELAY_MINUTES = 15

POLL_INTERVAL_SECONDS = 5
DEFAULT_BATCH_SIZE = 50

SessionFactory = Callable[[], Session]


def process_due_payment(
    session: Session,
    payment_id: UUID,
    adapter: BillerAdapter,
    *,
    now: datetime | None = None,
    notifier: PaymentOutcomeNotifier | None = None,
) -> bool:
    """
    Process one due Unknown payment.

    The caller owns the transaction and must commit or roll it back.
    PostgreSQL row locking prevents concurrent workers from querying
    the same payment at the same time.
    """

    current_time = now or datetime.now(timezone.utc)

    payment = session.scalar(
        select(Payment)
        .where(
            Payment.payment_id == payment_id,
            Payment.current_state == PaymentState.UNKNOWN.value,
            Payment.next_retry_at.is_not(None),
            Payment.next_retry_at <= current_time,
        )
        .with_for_update(skip_locked=True)
    )

    if payment is None:
        return False

    service = session.get(BillerService, payment.service_id)

    biller = (
        session.get(Biller, service.biller_id)
        if service is not None
        else None
    )

    result = PaymentState.UNKNOWN.value

    try:
        if service is None or biller is None:
            raise LookupError(
                "Biller or biller service not found for payment."
            )

        # This is a status inquiry only.
        # NEVER submit the original payment again here.
        result = adapter.query_status(
            biller_code=biller.code,
            reference=payment.reference_number,
            timeout_seconds=BILLER_TIMEOUT_SECONDS,
        )

        if result not in {
            PaymentState.COMPLETED.value,
            PaymentState.FAILED.value,
            PaymentState.UNKNOWN.value,
        }:
            logger.warning(
                "Unexpected status response for payment %s",
                payment.payment_id,
            )
            result = PaymentState.UNKNOWN.value

    except Exception:
        logger.exception(
            "Status inquiry failed for payment %s",
            payment.payment_id,
        )
        result = PaymentState.UNKNOWN.value

    # Count every completed inquiry attempt, including inconclusive results.
    payment.retry_count += 1

    if result in {
        PaymentState.COMPLETED.value,
        PaymentState.FAILED.value,
    }:
        PaymentService(
            session,
            adapter=adapter,
            notifier=notifier,
        ).resolve_unknown(
            payment.payment_id,
            result,
        )

        session.flush()
        return True

    # Still Unknown: schedule the next inquiry.
    if payment.retry_count == 1:
        payment.next_retry_at = (
            current_time
            + timedelta(minutes=FIRST_RETRY_DELAY_MINUTES)
        )

    elif payment.retry_count == 2:
        payment.next_retry_at = (
            current_time
            + timedelta(minutes=SECOND_RETRY_DELAY_MINUTES)
        )

    else:
        # Three inquiries have been attempted.
        # Keep the payment Unknown and held for manual reconciliation.
        payment.next_retry_at = None

        logger.warning(
            "Payment %s remains Unknown after three status inquiries. "
            "Manual reconciliation is required.",
            payment.payment_id,
        )

    session.flush()
    return True


def run_due_status_inquiries(
    *,
    session_factory: SessionFactory = SessionLocal,
    adapter: BillerAdapter | None = None,
    now: datetime | None = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
) -> int:
    """
    Find due Unknown payments and process each in its own transaction.

    Multiple worker instances may run safely. A locked payment is skipped.
    """

    if batch_size < 1:
        raise ValueError("batch_size must be at least 1.")

    current_time = now or datetime.now(timezone.utc)
    biller_adapter = adapter or build_biller_adapter_from_env()

    with session_factory() as scan_session:
        payment_ids = list(
            scan_session.scalars(
                select(Payment.payment_id)
                .where(
                    Payment.current_state == PaymentState.UNKNOWN.value,
                    Payment.next_retry_at.is_not(None),
                    Payment.next_retry_at <= current_time,
                )
                .order_by(Payment.next_retry_at.asc())
                .limit(batch_size)
            ).all()
        )

    processed = 0

    for payment_id in payment_ids:
        with session_factory() as session:
            try:
                notifier = PaymentNotificationsAdapter(session)

                was_processed = process_due_payment(
                    session,
                    payment_id,
                    biller_adapter,
                    now=current_time,
                    notifier=notifier,
                )

                if was_processed:
                    session.commit()
                    processed += 1
                else:
                    session.rollback()

            except Exception:
                session.rollback()
                logger.exception(
                    "Could not process retry for payment %s",
                    payment_id,
                )

    return processed


def run_worker_forever() -> None:
    """Continuously poll for due payment status inquiries."""

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    adapter = build_biller_adapter_from_env()

    logger.info("PayLink payment retry worker started.")

    while True:
        try:
            processed = run_due_status_inquiries(
                adapter=adapter,
            )

            if processed:
                logger.info(
                    "Processed %s due payment status inquiries.",
                    processed,
                )

        except Exception:
            logger.exception("Retry worker iteration failed.")

        time.sleep(POLL_INTERVAL_SECONDS)


if __name__ == "__main__":
    run_worker_forever()
