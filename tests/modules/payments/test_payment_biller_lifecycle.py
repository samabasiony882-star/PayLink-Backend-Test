from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4
from datetime import datetime, timedelta, timezone
from app.modules.payments.retry_worker import (
    process_due_payment,
    run_due_status_inquiries,
)

import pytest
import app.main

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.base import Base
from app.integrations.biller_adapter import MockBillerAdapter
from app.modules.billers.models import (
    Biller, BillerService, ProtocolType, ServiceCategory,
)
from app.modules.payments.models import (
    Payment,
    PaymentState,
    PaymentStateHistory,
)
from app.modules.payments.services import PaymentService
from app.modules.users.models import (
    AccountStatus, User, UserRole, VerificationLevel,
)
from app.modules.system_configs.models import SystemConfig
from app.modules.wallets.models import (
    Wallet,
    LedgerEntry,
    EntryType,
)
from app.modules.wallets.services import LedgerService, WalletService


@pytest.fixture
def session():
    engine = create_engine(
        "sqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)

    with Session(engine) as db:
        yield db

    Base.metadata.drop_all(engine)
    engine.dispose()


def setup_payment(db, result):
    customer = User(
        full_name="Payment Lifecycle Customer",
        email=f"{uuid4()}@example.test",
        phone_number=f"01{uuid4().int % 10**9:09d}",
        password_hash="test-hash",
        role=UserRole.CUSTOMER.value,
        verification_level=VerificationLevel.BASIC.value,
        account_status=AccountStatus.ACTIVE.value,
    )
    biller = Biller(
        name="Lifecycle Test Biller",
        code=f"TEST_{uuid4().hex[:10].upper()}",
        protocol_type=ProtocolType.REST_JSON.value,
        is_active=True,
    )
    db.add_all([customer, biller])
    db.flush()

    service_row = BillerService(
        biller_id=biller.biller_id,
        service_name="Mobile Recharge",
        category=ServiceCategory.MOBILE.value,
        required_input_fields={"account_identifier": "phone"},
        min_amount=Decimal("5.00"),
        max_amount=Decimal("10000.00"),
        supports_live_inquiry=False,
        is_active=True,
    )
    db.add(service_row)
    db.flush()

    wallet = WalletService(db).create_wallet(customer.user_id)
    LedgerService(db).top_up(wallet.wallet_id, Decimal("1000.00"))

    data = SimpleNamespace(
        service_id=service_row.service_id,
        account_identifier="01000000002",
        bill_amount=Decimal("100.00"),
        idempotency_key=f"lifecycle-{uuid4()}",
        agent_id=None,
    )

    service = PaymentService(
        db,
        adapter=MockBillerAdapter(result),
    )
    return customer, wallet, data, service


@pytest.mark.parametrize(
    ("result", "expected_state", "available", "held", "expected_entries"),
    [
        (
            PaymentState.COMPLETED.value,
            PaymentState.COMPLETED.value,
            Decimal("898.50"),
            Decimal("0.00"),
            { "Hold": 2, "FinalCharge": 1, "Fee": 1 },
        ),
        (
            PaymentState.FAILED.value,
            PaymentState.FAILED.value,
            Decimal("1000.00"),
            Decimal("0.00"),
            { "Hold": 2, "Release": 2 },
        ),
        (
            PaymentState.UNKNOWN.value,
            PaymentState.UNKNOWN.value,
            Decimal("898.50"),
            Decimal("101.50"),
            { "Hold": 2 },
        ),
    ],
)


class DelayedBillerAdapter:
    """Simulate a biller response that arrives after the allowed timeout."""

    def __init__(self, response_delay_seconds: float, result: str):
        self.response_delay_seconds = response_delay_seconds
        self.result = result
        self.timeout_seconds_received = None

    def pay(
        self,
        *,
        biller_code: str,
        account_identifier: str,
        amount: Decimal,
        reference: str,
        timeout_seconds: float,
    ) -> str:
        self.timeout_seconds_received = timeout_seconds

        if self.response_delay_seconds > timeout_seconds:
            raise TimeoutError(
                "Biller response exceeded the configured timeout."
            )

        return self.result


class RecordingNotifier:
    def __init__(self):
        self.states = []

    def notify_payment_outcome(self, payment):
        self.states.append(payment.current_state)
@pytest.mark.parametrize(
    ("result", "expected_state", "available", "held", "expected_entries"),
    [
        (
            PaymentState.COMPLETED.value,
            PaymentState.COMPLETED.value,
            Decimal("898.50"),
            Decimal("0.00"),
            {"Hold": 2, "FinalCharge": 1, "Fee": 1},
        ),
        (
            PaymentState.FAILED.value,
            PaymentState.REFUNDED.value,
            Decimal("1000.00"),
            Decimal("0.00"),
            {"Hold": 2, "Release": 2},
        ),
        (
            PaymentState.UNKNOWN.value,
            PaymentState.UNKNOWN.value,
            Decimal("898.50"),
            Decimal("101.50"),
            {"Hold": 2},
        ),
    ],
)
def test_payment_outcome_has_correct_wallet_and_ledger(
    session, result, expected_state, available, held, expected_entries
):
    customer, wallet, data, service = setup_payment(session, result)

    payment = service.create_payment(
        customer_id=customer.user_id,
        data=data,
    )

    assert payment.current_state == expected_state

    balances = WalletService(session).get_balances(wallet.wallet_id)
    assert balances.available_balance == available
    assert balances.held_balance == held

    entries = session.scalars(
        select(LedgerEntry).where(
            LedgerEntry.payment_id == payment.payment_id
        )
    ).all()

    actual_counts = {}
    for entry in entries:
        actual_counts[entry.entry_type] = (
            actual_counts.get(entry.entry_type, 0) + 1
        )

    assert actual_counts == expected_entries


def test_unknown_payment_can_be_resolved_to_failed(session):
    customer, wallet, data, service = setup_payment(
        session, PaymentState.UNKNOWN.value
    )

    payment = service.create_payment(
        customer_id=customer.user_id,
        data=data,
    )

    assert payment.current_state == PaymentState.UNKNOWN.value

    before = WalletService(session).get_balances(wallet.wallet_id)
    assert before.available_balance == Decimal("898.50")
    assert before.held_balance == Decimal("101.50")

    resolved = service.resolve_unknown(
        payment.payment_id,
        PaymentState.FAILED.value,
    )

    assert resolved.current_state == PaymentState.REFUNDED.value

    after = WalletService(session).get_balances(wallet.wallet_id)
    assert after.available_balance == Decimal("1000.00")
    assert after.held_balance == Decimal("0.00")


def test_idempotent_retry_does_not_charge_twice(session):
    customer, wallet, data, service = setup_payment(
        session, PaymentState.COMPLETED.value
    )

    first = service.create_payment(
        customer_id=customer.user_id,
        data=data,
    )
    balance_after_first = WalletService(session).get_balances(wallet.wallet_id)

    second = service.create_payment(
        customer_id=customer.user_id,
        data=data,
    )
    balance_after_second = WalletService(session).get_balances(wallet.wallet_id)

    assert first.payment_id == second.payment_id
    assert balance_after_first == balance_after_second

    payments = session.scalars(select(Payment)).all()
    assert len(payments) == 1

    entries = session.scalars(
        select(LedgerEntry).where(
            LedgerEntry.payment_id == first.payment_id
        )
    ).all()
    assert len(entries) == 4


def test_biller_timeout_after_10_seconds_leaves_payment_unknown_and_funds_held(
    session,
):
    customer, wallet, data, _ = setup_payment(
        session, PaymentState.COMPLETED.value
    )

    adapter = DelayedBillerAdapter(
        response_delay_seconds=12,
        result=PaymentState.COMPLETED.value,
    )
    notifier = RecordingNotifier()

    service = PaymentService(
        session,
        adapter=adapter,
        notifier=notifier,
    )

    payment = service.create_payment(
        customer_id=customer.user_id,
        data=data,
    )

    # The payment adapter must receive the 10-second deadline.
    assert adapter.timeout_seconds_received == 10.0

    # A late response must not be treated as a confirmed payment.
    assert payment.current_state == PaymentState.UNKNOWN.value

    # The original funds must remain held.
    balances = WalletService(session).get_balances(wallet.wallet_id)
    assert balances.available_balance == Decimal("898.50")
    assert balances.held_balance == Decimal("101.50")

    # No final charge or fee must be recorded.
    entries = session.scalars(
        select(LedgerEntry).where(
            LedgerEntry.payment_id == payment.payment_id
        )
    ).all()

    assert len(entries) == 2
    assert all(
        entry.entry_type == EntryType.HOLD.value
        for entry in entries
    )

    # The customer outcome notifier receives the processing state.
    assert notifier.states == [PaymentState.UNKNOWN.value]


def test_unknown_payment_schedules_first_status_inquiry(session):
    customer, wallet, data, service = setup_payment(
        session, PaymentState.UNKNOWN.value
    )

    started_at = datetime.now(timezone.utc)

    payment = service.create_payment(
        customer_id=customer.user_id,
        data=data,
    )

    finished_at = datetime.now(timezone.utc)

    assert payment.current_state == PaymentState.UNKNOWN.value
    assert payment.retry_count == 0

    assert payment.next_retry_at is not None

    assert (
        started_at + timedelta(minutes=1)
        <= payment.next_retry_at
        <= finished_at + timedelta(minutes=1)
    )

    balances = WalletService(session).get_balances(wallet.wallet_id)
    assert balances.held_balance == Decimal("101.50")


def test_unknown_payment_retries_after_5_and_15_minutes_then_stops(session):
    customer, wallet, data, service = setup_payment(
        session,
        PaymentState.UNKNOWN.value,
    )

    now = datetime.now(timezone.utc)

    payment = service.create_payment(
        customer_id=customer.user_id,
        data=data,
    )

    adapter = MockBillerAdapter(
        PaymentState.UNKNOWN.value,
        status_result=PaymentState.UNKNOWN.value,
    )

    expected_delays = [5, 15, None]

    for attempt, expected_delay in enumerate(expected_delays, start=1):
        payment.next_retry_at = now - timedelta(seconds=1)
        session.flush()

        processed = process_due_payment(
            session,
            payment.payment_id,
            adapter,
            now=now,
        )

        assert processed is True
        assert payment.retry_count == attempt
        assert payment.current_state == PaymentState.UNKNOWN.value

        if expected_delay is None:
            assert payment.next_retry_at is None
        else:
            assert payment.next_retry_at == (
                now + timedelta(minutes=expected_delay)
            )

    balances = WalletService(session).get_balances(wallet.wallet_id)

    assert balances.available_balance == Decimal("898.50")
    assert balances.held_balance == Decimal("101.50")


@pytest.mark.parametrize(
    ("status_result", "expected_state", "available", "held"),
    [
        (
            PaymentState.COMPLETED.value,
            PaymentState.COMPLETED.value,
            Decimal("898.50"),
            Decimal("0.00"),
        ),
        (
            PaymentState.FAILED.value,
            PaymentState.REFUNDED.value,
            Decimal("1000.00"),
            Decimal("0.00"),
        ),
    ],
)
def test_retry_status_inquiry_resolves_unknown_payment(
    session,
    status_result,
    expected_state,
    available,
    held,
):
    customer, wallet, data, service = setup_payment(
        session,
        PaymentState.UNKNOWN.value,
    )

    payment = service.create_payment(
        customer_id=customer.user_id,
        data=data,
    )

    now = datetime.now(timezone.utc)
    payment.next_retry_at = now - timedelta(seconds=1)
    session.flush()

    adapter = MockBillerAdapter(
        PaymentState.UNKNOWN.value,
        status_result=status_result,
    )

    processed = process_due_payment(
        session,
        payment.payment_id,
        adapter,
        now=now,
    )

    assert processed is True
    assert payment.current_state == expected_state
    assert payment.retry_count == 1
    assert payment.next_retry_at is None

    balances = WalletService(session).get_balances(wallet.wallet_id)

    assert balances.available_balance == available
    assert balances.held_balance == held


def test_retry_worker_does_not_process_payment_before_due_time(session):
    customer, wallet, data, service = setup_payment(
        session,
        PaymentState.UNKNOWN.value,
    )

    payment = service.create_payment(
        customer_id=customer.user_id,
        data=data,
    )

    adapter = MockBillerAdapter(
        PaymentState.UNKNOWN.value,
        status_result=PaymentState.COMPLETED.value,
    )

    processed = process_due_payment(
        session,
        payment.payment_id,
        adapter,
        now=datetime.now(timezone.utc),
    )

    assert processed is False
    assert payment.current_state == PaymentState.UNKNOWN.value
    assert payment.retry_count == 0


@pytest.mark.integration
def test_postgresql_retry_worker_skips_payment_locked_by_another_worker(
    pg_test_engine,
):
    """Two workers must never process the same locked payment concurrently."""

    Base.metadata.create_all(
        bind=pg_test_engine,
        tables=[
            User.__table__,
            Wallet.__table__,
            Biller.__table__,
            BillerService.__table__,
            Payment.__table__,
            PaymentStateHistory.__table__,
            LedgerEntry.__table__,
            SystemConfig.__table__,
        ],
    )

    session_factory = sessionmaker(
        bind=pg_test_engine,
        autoflush=False,
        expire_on_commit=False,
    )

    payment_id = None
    wallet_id = None
    customer_id = None
    service_id = None
    biller_id = None

    class CountingAdapter:
        def __init__(self):
            self.query_calls = 0
            self.pay_calls = 0

        def pay(self, **kwargs):
            self.pay_calls += 1
            raise AssertionError(
                "Retry worker must never resubmit a payment."
            )

        def query_status(self, **kwargs):
            self.query_calls += 1
            return PaymentState.UNKNOWN.value

    adapter = CountingAdapter()
    now = datetime.now(timezone.utc)

    try:
        # Create and commit an Unknown payment in the dedicated test DB.
        with session_factory() as setup_session:
            customer, wallet, data, service = setup_payment(
                setup_session,
                PaymentState.UNKNOWN.value,
            )

            payment = service.create_payment(
                customer_id=customer.user_id,
                data=data,
            )

            payment.next_retry_at = now - timedelta(seconds=1)

            payment_id = payment.payment_id
            wallet_id = wallet.wallet_id
            customer_id = customer.user_id
            service_id = data.service_id
            biller_id = service.session.get(
                BillerService,
                data.service_id,
            ).biller_id

            setup_session.commit()

        # Worker 1 locks the payment row.
        with session_factory() as worker_one_session:
            locked_payment = worker_one_session.scalar(
                select(Payment)
                .where(Payment.payment_id == payment_id)
                .with_for_update()
            )

            assert locked_payment is not None
            assert locked_payment.current_state == PaymentState.UNKNOWN.value

            # Worker 2 attempts to process the same payment.
            # SKIP LOCKED must make it skip the locked row.
            processed = run_due_status_inquiries(
                session_factory=session_factory,
                adapter=adapter,
                now=now,
            )

            assert processed == 0
            assert adapter.query_calls == 0

            worker_one_session.rollback()

        # Once Worker 1 releases the lock, the payment becomes processable.
        processed = run_due_status_inquiries(
            session_factory=session_factory,
            adapter=adapter,
            now=now,
        )

        assert processed == 1
        assert adapter.query_calls == 1

        # Verify the payment was queried exactly once and rescheduled.
        with session_factory() as verify_session:
            refreshed = verify_session.get(Payment, payment_id)

            assert refreshed is not None
            assert refreshed.current_state == PaymentState.UNKNOWN.value
            assert refreshed.retry_count == 1
            assert refreshed.next_retry_at == (
                now + timedelta(minutes=5)
            )

        # A status inquiry must never submit the payment again.
        assert adapter.pay_calls == 0

    finally:
        if payment_id is not None:
            with session_factory() as cleanup:
                cleanup.query(PaymentStateHistory).filter(
                    PaymentStateHistory.payment_id == payment_id
                ).delete(synchronize_session=False)

                if wallet_id is not None:
                    cleanup.query(LedgerEntry).filter(
                        LedgerEntry.wallet_id == wallet_id
                    ).delete(synchronize_session=False)

                cleanup.query(Payment).filter(
                    Payment.payment_id == payment_id
                ).delete(synchronize_session=False)

                if wallet_id is not None:
                    cleanup.query(Wallet).filter(
                        Wallet.wallet_id == wallet_id
                    ).delete(synchronize_session=False)

                if service_id is not None:
                    cleanup.query(BillerService).filter(
                        BillerService.service_id == service_id
                    ).delete(synchronize_session=False)

                if biller_id is not None:
                    cleanup.query(Biller).filter(
                        Biller.biller_id == biller_id
                    ).delete(synchronize_session=False)

                if customer_id is not None:
                    cleanup.query(User).filter(
                        User.user_id == customer_id
                    ).delete(synchronize_session=False)

                cleanup.commit()


def test_reusing_idempotency_key_with_changed_payload_is_rejected(session):
    from app.modules.payments.exceptions import IdempotencyConflictError

    customer, wallet, data, service = setup_payment(
        session, PaymentState.COMPLETED.value
    )

    first = service.create_payment(customer_id=customer.user_id, data=data)
    balances_before = WalletService(session).get_balances(wallet.wallet_id)
    entries_before = session.scalars(
        select(LedgerEntry).where(LedgerEntry.payment_id == first.payment_id)
    ).all()

    changed_data = SimpleNamespace(
        service_id=data.service_id,
        account_identifier=data.account_identifier,
        bill_amount=Decimal("125.00"),
        idempotency_key=data.idempotency_key,
        agent_id=data.agent_id,
    )

    with pytest.raises(IdempotencyConflictError):
        service.create_payment(
            customer_id=customer.user_id,
            data=changed_data,
        )

    balances_after = WalletService(session).get_balances(wallet.wallet_id)
    entries_after = session.scalars(
        select(LedgerEntry).where(LedgerEntry.payment_id == first.payment_id)
    ).all()
    payments = session.scalars(
        select(Payment).where(Payment.customer_id == customer.user_id)
    ).all()

    assert len(payments) == 1
    assert len(entries_after) == len(entries_before)
    assert balances_after == balances_before


def test_aquaco_rejection_fails_payment_and_releases_all_held_funds(session):
    class AquaCoRejectionAdapter:
        last_error_code = "AMOUNT_EXCEEDS_BILL"
        last_error_message = "Payment amount is above the outstanding bill."

        def pay(self, **kwargs):
            return PaymentState.FAILED.value

        def query_status(self, **kwargs):
            return PaymentState.FAILED.value

    customer, wallet, data, _ = setup_payment(
        session, PaymentState.COMPLETED.value
    )
    service = PaymentService(session, adapter=AquaCoRejectionAdapter())

    payment = service.create_payment(
        customer_id=customer.user_id,
        data=data,
    )

    assert payment.current_state == PaymentState.REFUNDED.value

    balances = WalletService(session).get_balances(wallet.wallet_id)
    assert balances.available_balance == Decimal("1000.00")
    assert balances.held_balance == Decimal("0.00")

    entries = session.scalars(
        select(LedgerEntry).where(LedgerEntry.payment_id == payment.payment_id)
    ).all()
    entry_types = [entry.entry_type for entry in entries]

    assert entry_types.count(EntryType.HOLD.value) == 2
    assert entry_types.count(EntryType.RELEASE.value) == 2
    assert EntryType.FINAL_CHARGE.value not in entry_types
