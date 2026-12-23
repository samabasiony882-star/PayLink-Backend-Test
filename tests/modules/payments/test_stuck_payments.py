from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from app.modules.payments.models import Payment, PaymentState
from app.workers.retry_worker import recover_stuck_payments
from tests.modules.payments.test_payment_reconciliation_router import (  # noqa: F401
    actors,
    engine,
    payment_context,
    session,
)


def _mark_sent(session, payment, *, age):
    payment.current_state = PaymentState.SENT_TO_BILLER.value
    payment.updated_at = datetime.now(timezone.utc) - age
    session.commit()


def _recover(engine):
    return recover_stuck_payments(session_factory=lambda: Session(engine))


def test_interrupted_payment_becomes_unknown(engine, session, payment_context):
    payment_id = payment_context.payment.payment_id
    _mark_sent(session, payment_context.payment, age=timedelta(minutes=5))

    assert _recover(engine) == 1

    session.expire_all()
    payment = session.get(Payment, payment_id)
    assert payment.current_state == PaymentState.UNKNOWN.value
    assert payment.next_retry_at is not None


def test_recent_payment_is_left_alone(engine, session, payment_context):
    _mark_sent(session, payment_context.payment, age=timedelta(seconds=5))

    assert _recover(engine) == 0
