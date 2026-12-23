import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from unittest.mock import patch
from threading import Lock

import pytest
from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from app.core.base import Base
from app.modules.billers.models import (
    Biller,
    BillerService,
    ProtocolType,
    ServiceCategory,
)
from app.modules.payments.exceptions import VelocityLimitExceededError
from app.modules.payments.models import Payment, PaymentState, PaymentStateHistory
from app.modules.payments.services import PaymentService
from app.modules.users.models import AccountStatus, User, UserRole
from app.modules.wallets.exceptions import (
    DuplicateOperationError,
    InsufficientAvailableBalanceError,
    InsufficientHeldBalanceError,
    InvalidAmountError,
    InvalidOperationStateError,
    OwnershipMismatchError,
    PaymentNotFoundError,
    UnsupportedLedgerOperationError,
    UserNotFoundError,
    WalletAlreadyExistsError,
    WalletError,
    WalletNotFoundError,
)
from app.modules.wallets.models import (
    BalanceBucket,
    EntryDirection,
    EntryType,
    LedgerEntry,
    Wallet,
)
from app.modules.wallets.services import LedgerService, WalletService
from app.modules.system_configs.models import SystemConfig


@pytest.fixture
def db_session() -> Generator[Session, None, None]:
    """Isolated in-memory SQLite session with foreign keys enabled.

    Note: SQLite ignores SELECT ... FOR UPDATE; real row-level locking and
    concurrency are covered by the @pytest.mark.integration PostgreSQL tests.
    """
    engine = create_engine("sqlite:///:memory:")

    @event.listens_for(engine, "connect")
    def _enable_sqlite_fks(dbapi_connection: object, _record: object) -> None:
        # pysqlite requires explicit BEGIN emission for real SAVEPOINT rollback semantics.
        dbapi_connection.isolation_level = None  # type: ignore[attr-defined]
        cursor = dbapi_connection.cursor()  # type: ignore[attr-defined]
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    @event.listens_for(engine, "begin")
    def _emit_begin(conn: object) -> None:
        conn.exec_driver_sql("BEGIN")  # type: ignore[attr-defined]

    Base.metadata.create_all(
        bind=engine,
        tables=[
            User.__table__,
            Wallet.__table__,
            Biller.__table__,
            BillerService.__table__,
            Payment.__table__,
            LedgerEntry.__table__,
        ],
    )
    testing_session_local = sessionmaker(
        bind=engine,
        autoflush=False,
        expire_on_commit=False,
    )
    session = testing_session_local()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def _create_user(session: Session, *, role: UserRole = UserRole.CUSTOMER) -> User:
    token = uuid.uuid4().hex[:8]
    user = User(
        full_name=f"User {token}",
        email=f"user-{token}@example.com",
        phone_number=f"+2010{uuid.uuid4().int % 100_000_000:08d}",
        password_hash="$argon2id$v=19$example-hash",
        role=role,
    )
    session.add(user)
    session.flush()
    return user


def _create_service(session: Session) -> BillerService:
    token = uuid.uuid4().hex[:8]
    biller = Biller(
        name=f"ElectroCo {token}",
        code=f"ELEC_{token}",
        protocol_type=ProtocolType.REST_JSON,
    )
    session.add(biller)
    session.flush()

    service = BillerService(
        biller_id=biller.biller_id,
        service_name="Residential Electricity",
        category=ServiceCategory.ELECTRICITY,
        required_input_fields={"meter_number": {"type": "string", "required": True}},
        min_amount=Decimal("5.00"),
        max_amount=Decimal("10000.00"),
        supports_live_inquiry=True,
    )
    session.add(service)
    session.flush()
    return service


def _create_payment(
    session: Session,
    customer_id: uuid.UUID,
    service_id: uuid.UUID,
    *,
    agent_id: uuid.UUID | None = None,
    bill_amount: Decimal = Decimal("100.00"),
    service_fee: Decimal = Decimal("2.50"),
    current_state: PaymentState = PaymentState.INITIATED,
) -> Payment:
    token = uuid.uuid4().hex[:10]
    payment = Payment(
        reference_number=f"PL-{token}",
        idempotency_key=f"idem-{token}",
        customer_id=customer_id,
        agent_id=agent_id,
        service_id=service_id,
        account_identifier="MTR-12345678",
        bill_amount=bill_amount,
        service_fee=service_fee,
        total_amount=bill_amount + service_fee,
        current_state=current_state.value,
    )
    session.add(payment)
    session.flush()
    return payment


def _assert_balances_match_ledger(
    wallet_service: WalletService, wallet_id: uuid.UUID
) -> None:
    cached = wallet_service.get_balances(wallet_id)
    computed = wallet_service.calculate_ledger_balances(wallet_id)
    assert cached.available_balance == computed.available_balance
    assert cached.held_balance == computed.held_balance


# ---------------------------------------------------------------------------
# 1 & 2. Wallet creation, retrieval, and duplicate prevention
# ---------------------------------------------------------------------------


def test_wallet_create_retrieve_and_initial_balances(db_session: Session) -> None:
    user = _create_user(db_session)
    service = WalletService(db_session)

    wallet = service.create_wallet(user.user_id)
    assert wallet.user_id == user.user_id
    assert wallet.currency == "EGP"
    assert wallet.available_balance == Decimal("0.00")
    assert wallet.held_balance == Decimal("0.00")

    by_id = service.get_wallet(wallet.wallet_id)
    by_user = service.get_wallet_by_user_id(user.user_id)
    assert by_id.wallet_id == by_user.wallet_id == wallet.wallet_id

    balances = service.get_balances(wallet.wallet_id)
    user_balances = service.get_balances_by_user_id(user.user_id)
    assert balances == user_balances
    assert balances.available_balance == Decimal("0.00")
    assert balances.held_balance == Decimal("0.00")
    _assert_balances_match_ledger(service, wallet.wallet_id)


def test_wallet_create_missing_user_and_lookup_missing_wallet(
    db_session: Session,
) -> None:
    service = WalletService(db_session)
    missing_id = uuid.uuid4()

    with pytest.raises(UserNotFoundError):
        service.create_wallet(missing_id)
    with pytest.raises(WalletNotFoundError):
        service.get_wallet(missing_id)
    with pytest.raises(WalletNotFoundError):
        service.get_wallet_by_user_id(missing_id)
    with pytest.raises(WalletNotFoundError):
        service.get_balances(missing_id)
    with pytest.raises(WalletNotFoundError):
        service.calculate_ledger_balances(missing_id)


@pytest.mark.parametrize(
    "bad_currency",
    ["egp", "USD", "EUR", "ZZZ", "123", "EG", "EGP1", ""],
)
def test_wallet_create_invalid_currency_rejected(
    db_session: Session, bad_currency: str
) -> None:
    user = _create_user(db_session)
    service = WalletService(db_session)
    with pytest.raises(WalletError, match="Unsupported currency"):
        service.create_wallet(user.user_id, currency=bad_currency)


def test_wallet_duplicate_creation_prevented(db_session: Session) -> None:
    user = _create_user(db_session)
    service = WalletService(db_session)
    service.create_wallet(user.user_id)

    with pytest.raises(WalletAlreadyExistsError):
        service.create_wallet(user.user_id)


def test_wallet_service_does_not_commit_caller_transaction(
    db_session: Session,
) -> None:
    user = _create_user(db_session)
    db_session.commit()

    wallet_service = WalletService(db_session)
    ledger_service = LedgerService(db_session)

    wallet = wallet_service.create_wallet(user.user_id)
    ledger_service.top_up(wallet.wallet_id, Decimal("250.00"))
    db_session.rollback()

    with pytest.raises(WalletNotFoundError):
        wallet_service.get_wallet(wallet.wallet_id)


# ---------------------------------------------------------------------------
# 3. TopUp and balance updates
# ---------------------------------------------------------------------------


def test_top_up_credits_available_with_null_payment_id(db_session: Session) -> None:
    user = _create_user(db_session)
    wallet_service = WalletService(db_session)
    ledger_service = LedgerService(db_session)

    wallet = wallet_service.create_wallet(user.user_id)
    entry = ledger_service.top_up(
        wallet.wallet_id, Decimal("500.25"), description="Agent cash top-up"
    )

    assert entry.wallet_id == wallet.wallet_id
    assert entry.payment_id is None
    assert entry.entry_type == EntryType.TOP_UP.value
    assert entry.balance_bucket == BalanceBucket.AVAILABLE.value
    assert entry.direction == EntryDirection.CREDIT.value
    assert entry.amount == Decimal("500.25")
    assert entry.description == "Agent cash top-up"

    balances = wallet_service.get_balances(wallet.wallet_id)
    assert balances.available_balance == Decimal("500.25")
    assert balances.held_balance == Decimal("0.00")
    _assert_balances_match_ledger(wallet_service, wallet.wallet_id)


# ---------------------------------------------------------------------------
# 4. Hold paired ledger entries
# ---------------------------------------------------------------------------


def test_hold_funds_creates_paired_entries_for_total_amount(
    db_session: Session,
) -> None:
    customer = _create_user(db_session)
    service = _create_service(db_session)
    wallet_service = WalletService(db_session)
    ledger_service = LedgerService(db_session)

    wallet = wallet_service.create_wallet(customer.user_id)
    ledger_service.top_up(wallet.wallet_id, Decimal("200.00"))
    payment = _create_payment(
        db_session,
        customer.user_id,
        service.service_id,
        bill_amount=Decimal("100.00"),
        service_fee=Decimal("2.50"),
    )

    debit, credit = ledger_service.hold_funds(
        wallet.wallet_id, payment.payment_id, description="Hold for bill payment"
    )

    assert debit.entry_type == EntryType.HOLD.value
    assert debit.balance_bucket == BalanceBucket.AVAILABLE.value
    assert debit.direction == EntryDirection.DEBIT.value
    assert debit.amount == Decimal("102.50")
    assert debit.payment_id == payment.payment_id

    assert credit.entry_type == EntryType.HOLD.value
    assert credit.balance_bucket == BalanceBucket.HELD.value
    assert credit.direction == EntryDirection.CREDIT.value
    assert credit.amount == Decimal("102.50")
    assert credit.payment_id == payment.payment_id

    balances = wallet_service.get_balances(wallet.wallet_id)
    assert balances.available_balance == Decimal("97.50")
    assert balances.held_balance == Decimal("102.50")
    _assert_balances_match_ledger(wallet_service, wallet.wallet_id)


# ---------------------------------------------------------------------------
# 5. Release paired ledger entries
# ---------------------------------------------------------------------------


def test_release_held_funds_restores_exact_held_amount(db_session: Session) -> None:
    customer = _create_user(db_session)
    service = _create_service(db_session)
    wallet_service = WalletService(db_session)
    ledger_service = LedgerService(db_session)

    wallet = wallet_service.create_wallet(customer.user_id)
    ledger_service.top_up(wallet.wallet_id, Decimal("200.00"))
    payment = _create_payment(db_session, customer.user_id, service.service_id)
    ledger_service.hold_funds(wallet.wallet_id, payment.payment_id)

    payment.current_state = PaymentState.FAILED.value
    db_session.flush()

    debit, credit = ledger_service.release_held_funds(
        wallet.wallet_id, payment.payment_id, description="Biller refused payment"
    )

    assert debit.entry_type == EntryType.RELEASE.value
    assert debit.balance_bucket == BalanceBucket.HELD.value
    assert debit.direction == EntryDirection.DEBIT.value
    assert debit.amount == Decimal("102.50")
    assert debit.payment_id == payment.payment_id

    assert credit.entry_type == EntryType.RELEASE.value
    assert credit.balance_bucket == BalanceBucket.AVAILABLE.value
    assert credit.direction == EntryDirection.CREDIT.value
    assert credit.amount == Decimal("102.50")
    assert credit.payment_id == payment.payment_id

    balances = wallet_service.get_balances(wallet.wallet_id)
    assert balances.available_balance == Decimal("200.00")
    assert balances.held_balance == Decimal("0.00")
    _assert_balances_match_ledger(wallet_service, wallet.wallet_id)


@pytest.mark.parametrize(
    "state",
    [
        PaymentState.INITIATED,
        PaymentState.FUNDS_HELD,
        PaymentState.SENT_TO_BILLER,
        PaymentState.UNKNOWN,
        PaymentState.COMPLETED,
        PaymentState.REJECTED,
        PaymentState.REFUNDED,
    ],
)
def test_release_rejected_for_non_failed_states(
    db_session: Session, state: PaymentState
) -> None:
    customer = _create_user(db_session)
    service = _create_service(db_session)
    wallet_service = WalletService(db_session)
    ledger_service = LedgerService(db_session)

    wallet = wallet_service.create_wallet(customer.user_id)
    ledger_service.top_up(wallet.wallet_id, Decimal("200.00"))
    payment = _create_payment(db_session, customer.user_id, service.service_id)
    ledger_service.hold_funds(wallet.wallet_id, payment.payment_id)

    payment.current_state = state.value
    db_session.flush()

    with pytest.raises(InvalidOperationStateError):
        ledger_service.release_held_funds(wallet.wallet_id, payment.payment_id)
    _assert_balances_match_ledger(wallet_service, wallet.wallet_id)


# ---------------------------------------------------------------------------
# 6, 7, 8. FinalCharge, Fee, Agent Commission & Zero-fee behavior (9)
# ---------------------------------------------------------------------------


def test_final_charge_fee_and_agent_commission_full_lifecycle(
    db_session: Session,
) -> None:
    customer = _create_user(db_session, role=UserRole.CUSTOMER)
    agent = _create_user(db_session, role=UserRole.AGENT)
    service = _create_service(db_session)
    wallet_service = WalletService(db_session)
    ledger_service = LedgerService(db_session)

    customer_wallet = wallet_service.create_wallet(customer.user_id)
    agent_wallet = wallet_service.create_wallet(agent.user_id)

    # ID-01: Customer cash top-up funds the payment; agent wallet does NOT.
    ledger_service.top_up(customer_wallet.wallet_id, Decimal("300.00"))
    payment = _create_payment(
        db_session,
        customer.user_id,
        service.service_id,
        agent_id=agent.user_id,
        bill_amount=Decimal("100.00"),
        service_fee=Decimal("2.50"),
    )
    ledger_service.hold_funds(customer_wallet.wallet_id, payment.payment_id)

    payment.current_state = PaymentState.COMPLETED.value
    db_session.flush()

    charge = ledger_service.record_final_charge(
        customer_wallet.wallet_id, payment.payment_id
    )
    fee = ledger_service.record_fee(customer_wallet.wallet_id, payment.payment_id)
    commission = ledger_service.credit_agent_commission(
        agent_wallet.wallet_id, payment.payment_id
    )

    assert charge.entry_type == EntryType.FINAL_CHARGE.value
    assert charge.balance_bucket == BalanceBucket.HELD.value
    assert charge.direction == EntryDirection.DEBIT.value
    assert charge.amount == Decimal("100.00")

    assert fee is not None
    assert fee.entry_type == EntryType.FEE.value
    assert fee.balance_bucket == BalanceBucket.HELD.value
    assert fee.direction == EntryDirection.DEBIT.value
    assert fee.amount == Decimal("2.50")

    assert commission is not None
    assert commission.entry_type == EntryType.COMMISSION.value
    assert commission.balance_bucket == BalanceBucket.AVAILABLE.value
    assert commission.direction == EntryDirection.CREDIT.value
    assert commission.amount == Decimal("1.00")  # 40% of 2.50
    assert commission.wallet_id == agent_wallet.wallet_id

    cust_bal = wallet_service.get_balances(customer_wallet.wallet_id)
    assert cust_bal.available_balance == Decimal("197.50")
    assert cust_bal.held_balance == Decimal("0.00")

    agent_bal = wallet_service.get_balances(agent_wallet.wallet_id)
    assert agent_bal.available_balance == Decimal("1.00")
    assert agent_bal.held_balance == Decimal("0.00")

    _assert_balances_match_ledger(wallet_service, customer_wallet.wallet_id)
    _assert_balances_match_ledger(wallet_service, agent_wallet.wallet_id)
    assert len(ledger_service.list_entries(customer_wallet.wallet_id)) == 5
    assert len(ledger_service.list_entries(agent_wallet.wallet_id)) == 1


def test_commission_rounding_half_up_to_two_decimals(db_session: Session) -> None:
    customer = _create_user(db_session, role=UserRole.CUSTOMER)
    agent = _create_user(db_session, role=UserRole.AGENT)
    service = _create_service(db_session)
    wallet_service = WalletService(db_session)
    ledger_service = LedgerService(db_session)

    customer_wallet = wallet_service.create_wallet(customer.user_id)
    agent_wallet = wallet_service.create_wallet(agent.user_id)
    ledger_service.top_up(customer_wallet.wallet_id, Decimal("200.00"))
    # 40% of 1.51 = 0.604 -> 0.60; 40% of 1.54 = 0.616 -> 0.62
    payment = _create_payment(
        db_session,
        customer.user_id,
        service.service_id,
        agent_id=agent.user_id,
        bill_amount=Decimal("100.00"),
        service_fee=Decimal("1.54"),
    )
    ledger_service.hold_funds(customer_wallet.wallet_id, payment.payment_id)
    payment.current_state = PaymentState.COMPLETED.value
    db_session.flush()
    ledger_service.record_final_charge(customer_wallet.wallet_id, payment.payment_id)
    ledger_service.record_fee(customer_wallet.wallet_id, payment.payment_id)

    commission = ledger_service.credit_agent_commission(
        agent_wallet.wallet_id, payment.payment_id
    )
    assert commission is not None
    assert commission.amount == Decimal("0.62")
    _assert_balances_match_ledger(wallet_service, agent_wallet.wallet_id)


def test_zero_fee_skips_fee_and_commission_entries(db_session: Session) -> None:
    customer = _create_user(db_session, role=UserRole.CUSTOMER)
    agent = _create_user(db_session, role=UserRole.AGENT)
    service = _create_service(db_session)
    wallet_service = WalletService(db_session)
    ledger_service = LedgerService(db_session)

    customer_wallet = wallet_service.create_wallet(customer.user_id)
    agent_wallet = wallet_service.create_wallet(agent.user_id)
    ledger_service.top_up(customer_wallet.wallet_id, Decimal("200.00"))
    payment = _create_payment(
        db_session,
        customer.user_id,
        service.service_id,
        agent_id=agent.user_id,
        bill_amount=Decimal("100.00"),
        service_fee=Decimal("0.00"),
    )
    ledger_service.hold_funds(customer_wallet.wallet_id, payment.payment_id)
    payment.current_state = PaymentState.COMPLETED.value
    db_session.flush()

    ledger_service.record_final_charge(customer_wallet.wallet_id, payment.payment_id)
    assert ledger_service.record_fee(customer_wallet.wallet_id, payment.payment_id) is None
    assert (
        ledger_service.credit_agent_commission(
            agent_wallet.wallet_id, payment.payment_id
        )
        is None
    )

    assert len(ledger_service.list_entries(agent_wallet.wallet_id)) == 0
    _assert_balances_match_ledger(wallet_service, customer_wallet.wallet_id)
    _assert_balances_match_ledger(wallet_service, agent_wallet.wallet_id)


def test_commission_rejected_for_self_service_payment(db_session: Session) -> None:
    customer = _create_user(db_session)
    agent = _create_user(db_session, role=UserRole.AGENT)
    service = _create_service(db_session)
    wallet_service = WalletService(db_session)
    ledger_service = LedgerService(db_session)

    agent_wallet = wallet_service.create_wallet(agent.user_id)
    payment = _create_payment(
        db_session,
        customer.user_id,
        service.service_id,
        agent_id=None,
        current_state=PaymentState.COMPLETED,
    )

    with pytest.raises(InvalidOperationStateError, match="agent-assisted"):
        ledger_service.credit_agent_commission(
            agent_wallet.wallet_id, payment.payment_id
        )


@pytest.mark.parametrize(
    "state",
    [
        PaymentState.INITIATED,
        PaymentState.FUNDS_HELD,
        PaymentState.SENT_TO_BILLER,
        PaymentState.FAILED,
        PaymentState.REJECTED,
        PaymentState.UNKNOWN,
        PaymentState.REFUNDED,
    ],
)
def test_commission_rejected_for_uncompleted_states(
    db_session: Session, state: PaymentState
) -> None:
    customer = _create_user(db_session)
    agent = _create_user(db_session, role=UserRole.AGENT)
    service = _create_service(db_session)
    wallet_service = WalletService(db_session)
    ledger_service = LedgerService(db_session)

    agent_wallet = wallet_service.create_wallet(agent.user_id)
    payment = _create_payment(
        db_session,
        customer.user_id,
        service.service_id,
        agent_id=agent.user_id,
        current_state=state,
    )

    with pytest.raises(InvalidOperationStateError):
        ledger_service.credit_agent_commission(
            agent_wallet.wallet_id, payment.payment_id
        )


def test_commission_requires_customer_final_charge_and_fee_first(
    db_session: Session,
) -> None:
    customer = _create_user(db_session, role=UserRole.CUSTOMER)
    agent = _create_user(db_session, role=UserRole.AGENT)
    service = _create_service(db_session)
    wallet_service = WalletService(db_session)
    ledger_service = LedgerService(db_session)

    cw = wallet_service.create_wallet(customer.user_id)
    aw = wallet_service.create_wallet(agent.user_id)
    ledger_service.top_up(cw.wallet_id, Decimal("200.00"))
    payment = _create_payment(
        db_session,
        customer.user_id,
        service.service_id,
        agent_id=agent.user_id,
        bill_amount=Decimal("100.00"),
        service_fee=Decimal("2.50"),
    )
    ledger_service.hold_funds(cw.wallet_id, payment.payment_id)
    payment.current_state = PaymentState.COMPLETED.value
    db_session.flush()

    # Neither FinalCharge nor Fee recorded yet.
    with pytest.raises(InvalidOperationStateError, match="FinalCharge"):
        ledger_service.credit_agent_commission(aw.wallet_id, payment.payment_id)

    # FinalCharge recorded, but non-zero Fee still missing.
    ledger_service.record_final_charge(cw.wallet_id, payment.payment_id)
    with pytest.raises(InvalidOperationStateError, match="Fee"):
        ledger_service.credit_agent_commission(aw.wallet_id, payment.payment_id)

    # After Fee is recorded, commission succeeds.
    ledger_service.record_fee(cw.wallet_id, payment.payment_id)
    commission = ledger_service.credit_agent_commission(
        aw.wallet_id, payment.payment_id
    )
    assert commission is not None
    assert commission.amount == Decimal("1.00")
    _assert_balances_match_ledger(wallet_service, cw.wallet_id)
    _assert_balances_match_ledger(wallet_service, aw.wallet_id)


def test_settle_completed_payment_atomic_agent_self_service_and_zero_fee(
    db_session: Session,
) -> None:
    customer = _create_user(db_session, role=UserRole.CUSTOMER)
    agent = _create_user(db_session, role=UserRole.AGENT)
    service = _create_service(db_session)
    wallet_service = WalletService(db_session)
    ledger_service = LedgerService(db_session)

    cw = wallet_service.create_wallet(customer.user_id)
    aw = wallet_service.create_wallet(agent.user_id)
    ledger_service.top_up(cw.wallet_id, Decimal("500.00"))

    # 1. Agent-assisted payment with fee.
    p_agent = _create_payment(
        db_session,
        customer.user_id,
        service.service_id,
        agent_id=agent.user_id,
        bill_amount=Decimal("100.00"),
        service_fee=Decimal("2.50"),
    )
    ledger_service.hold_funds(cw.wallet_id, p_agent.payment_id)
    p_agent.current_state = PaymentState.COMPLETED.value
    db_session.flush()

    res_agent = ledger_service.settle_completed_payment(
        cw.wallet_id, p_agent.payment_id, agent_wallet_id=aw.wallet_id
    )
    assert res_agent.final_charge.amount == Decimal("100.00")
    assert res_agent.fee is not None and res_agent.fee.amount == Decimal("2.50")
    assert res_agent.commission is not None and res_agent.commission.amount == Decimal("1.00")

    with pytest.raises(DuplicateOperationError):
        ledger_service.settle_completed_payment(
            cw.wallet_id, p_agent.payment_id, agent_wallet_id=aw.wallet_id
        )

    # 2. Self-service payment with fee.
    p_self = _create_payment(
        db_session,
        customer.user_id,
        service.service_id,
        agent_id=None,
        bill_amount=Decimal("50.00"),
        service_fee=Decimal("2.50"),
    )
    ledger_service.hold_funds(cw.wallet_id, p_self.payment_id)
    p_self.current_state = PaymentState.COMPLETED.value
    db_session.flush()

    res_self = ledger_service.settle_completed_payment(cw.wallet_id, p_self.payment_id)
    assert res_self.final_charge.amount == Decimal("50.00")
    assert res_self.fee is not None and res_self.fee.amount == Decimal("2.50")
    assert res_self.commission is None

    # 3. Zero-fee promotional agent-assisted payment.
    p_promo = _create_payment(
        db_session,
        customer.user_id,
        service.service_id,
        agent_id=agent.user_id,
        bill_amount=Decimal("75.00"),
        service_fee=Decimal("0.00"),
    )
    ledger_service.hold_funds(cw.wallet_id, p_promo.payment_id)
    p_promo.current_state = PaymentState.COMPLETED.value
    db_session.flush()

    res_promo = ledger_service.settle_completed_payment(
        cw.wallet_id, p_promo.payment_id, agent_wallet_id=aw.wallet_id
    )
    assert res_promo.final_charge.amount == Decimal("75.00")
    assert res_promo.fee is None
    assert res_promo.commission is None

    _assert_balances_match_ledger(wallet_service, cw.wallet_id)
    _assert_balances_match_ledger(wallet_service, aw.wallet_id)
    assert wallet_service.get_balances(cw.wallet_id).available_balance == Decimal("270.00")
    assert wallet_service.get_balances(cw.wallet_id).held_balance == Decimal("0.00")
    assert wallet_service.get_balances(aw.wallet_id).available_balance == Decimal("1.00")


def test_settle_completed_payment_rolls_back_all_legs_on_failure(
    db_session: Session,
) -> None:
    customer = _create_user(db_session, role=UserRole.CUSTOMER)
    agent = _create_user(db_session, role=UserRole.AGENT)
    service = _create_service(db_session)
    wallet_service = WalletService(db_session)
    ledger_service = LedgerService(db_session)

    cw = wallet_service.create_wallet(customer.user_id)
    aw = wallet_service.create_wallet(agent.user_id)
    ledger_service.top_up(cw.wallet_id, Decimal("200.00"))
    payment = _create_payment(
        db_session,
        customer.user_id,
        service.service_id,
        agent_id=agent.user_id,
        bill_amount=Decimal("100.00"),
        service_fee=Decimal("2.50"),
    )
    ledger_service.hold_funds(cw.wallet_id, payment.payment_id)
    payment.current_state = PaymentState.COMPLETED.value
    db_session.commit()

    # Fail when writing the 3rd entry (Commission).
    original_apply = ledger_service._apply_entry
    calls = 0

    def _fail_on_commission(*args: object, **kwargs: object) -> LedgerEntry:
        nonlocal calls
        calls += 1
        if calls == 3:
            raise RuntimeError("simulated commission failure")
        return original_apply(*args, **kwargs)  # type: ignore[arg-type]

    with patch.object(ledger_service, "_apply_entry", side_effect=_fail_on_commission):
        with pytest.raises(RuntimeError, match="simulated commission failure"):
            ledger_service.settle_completed_payment(
                cw.wallet_id, payment.payment_id, agent_wallet_id=aw.wallet_id
            )

    db_session.expire_all()
    assert wallet_service.get_balances(cw.wallet_id).held_balance == Decimal("102.50")
    assert wallet_service.get_balances(aw.wallet_id).available_balance == Decimal("0.00")
    assert len(ledger_service.list_entries(cw.wallet_id)) == 3  # 1 TopUp + 2 Hold only
    assert len(ledger_service.list_entries(aw.wallet_id)) == 0
    _assert_balances_match_ledger(wallet_service, cw.wallet_id)
    _assert_balances_match_ledger(wallet_service, aw.wallet_id)


def test_settle_completed_payment_validates_agent_wallet_and_caller_rollback(
    db_session: Session,
) -> None:
    customer = _create_user(db_session, role=UserRole.CUSTOMER)
    agent = _create_user(db_session, role=UserRole.AGENT)
    service = _create_service(db_session)
    wallet_service = WalletService(db_session)
    ledger_service = LedgerService(db_session)

    cw = wallet_service.create_wallet(customer.user_id)
    aw = wallet_service.create_wallet(agent.user_id)
    ledger_service.top_up(cw.wallet_id, Decimal("200.00"))
    payment = _create_payment(
        db_session,
        customer.user_id,
        service.service_id,
        agent_id=agent.user_id,
    )
    ledger_service.hold_funds(cw.wallet_id, payment.payment_id)
    payment.current_state = PaymentState.COMPLETED.value
    db_session.commit()

    # Missing agent wallet for agent-assisted payment.
    with pytest.raises(InvalidOperationStateError, match="Agent wallet is required"):
        ledger_service.settle_completed_payment(cw.wallet_id, payment.payment_id)

    # Wrong agent wallet.
    with pytest.raises(OwnershipMismatchError):
        ledger_service.settle_completed_payment(
            cw.wallet_id, payment.payment_id, agent_wallet_id=cw.wallet_id
        )

    # Valid settlement followed by caller rollback leaves DB unchanged.
    ledger_service.settle_completed_payment(
        cw.wallet_id, payment.payment_id, agent_wallet_id=aw.wallet_id
    )
    db_session.rollback()

    assert wallet_service.get_balances(cw.wallet_id).held_balance == Decimal("102.50")
    assert wallet_service.get_balances(aw.wallet_id).available_balance == Decimal("0.00")
    assert len(ledger_service.list_entries(cw.wallet_id)) == 3
    assert len(ledger_service.list_entries(aw.wallet_id)) == 0


# ---------------------------------------------------------------------------
# 10 & 11. Insufficient balance and invalid amounts
# ---------------------------------------------------------------------------


def test_hold_rejects_insufficient_available_balance(db_session: Session) -> None:
    customer = _create_user(db_session)
    service = _create_service(db_session)
    wallet_service = WalletService(db_session)
    ledger_service = LedgerService(db_session)

    wallet = wallet_service.create_wallet(customer.user_id)
    ledger_service.top_up(wallet.wallet_id, Decimal("100.00"))
    payment = _create_payment(
        db_session,
        customer.user_id,
        service.service_id,
        bill_amount=Decimal("100.00"),
        service_fee=Decimal("2.50"),
    )

    with pytest.raises(InsufficientAvailableBalanceError):
        ledger_service.hold_funds(wallet.wallet_id, payment.payment_id)

    entries = ledger_service.list_entries(wallet.wallet_id)
    assert len(entries) == 1
    assert entries[0].entry_type == EntryType.TOP_UP.value
    _assert_balances_match_ledger(wallet_service, wallet.wallet_id)


def test_release_and_final_charge_reject_insufficient_held_balance(
    db_session: Session,
) -> None:
    customer = _create_user(db_session)
    service = _create_service(db_session)
    wallet_service = WalletService(db_session)
    ledger_service = LedgerService(db_session)

    wallet = wallet_service.create_wallet(customer.user_id)
    ledger_service.top_up(wallet.wallet_id, Decimal("200.00"))
    payment = _create_payment(db_session, customer.user_id, service.service_id)
    ledger_service.hold_funds(wallet.wallet_id, payment.payment_id)

    # Simulate stale/corrupted cached held balance lower than required.
    wallet.held_balance = Decimal("10.00")
    db_session.flush()

    payment.current_state = PaymentState.FAILED.value
    db_session.flush()
    with pytest.raises(InsufficientHeldBalanceError):
        ledger_service.release_held_funds(wallet.wallet_id, payment.payment_id)

    payment.current_state = PaymentState.COMPLETED.value
    db_session.flush()
    with pytest.raises(InsufficientHeldBalanceError):
        ledger_service.record_final_charge(wallet.wallet_id, payment.payment_id)

    wallet.held_balance = Decimal("1.00")
    db_session.flush()
    with pytest.raises(InsufficientHeldBalanceError):
        ledger_service.record_fee(wallet.wallet_id, payment.payment_id)


@pytest.mark.parametrize(
    "bad_amount",
    [
        Decimal("0.00"),
        Decimal("-1.00"),
        Decimal("10.123"),
        Decimal("NaN"),
        Decimal("Infinity"),
        Decimal("10000000000.00"),
        10.5,
        10,
        "10.00",
        True,
    ],
)
def test_top_up_rejects_invalid_amounts(
    db_session: Session, bad_amount: object
) -> None:
    user = _create_user(db_session)
    wallet = WalletService(db_session).create_wallet(user.user_id)
    ledger_service = LedgerService(db_session)

    with pytest.raises(InvalidAmountError):
        ledger_service.top_up(wallet.wallet_id, bad_amount)  # type: ignore[arg-type]
    assert ledger_service.list_entries(wallet.wallet_id) == []


def test_record_refund_credits_only_bill_amount_to_available_balance(
    db_session: Session,
) -> None:
    customer = _create_user(db_session)
    agent = _create_user(db_session, role=UserRole.AGENT)

    service = _create_service(db_session)
    wallet_service = WalletService(db_session)
    ledger_service = LedgerService(db_session)

    customer_wallet = wallet_service.create_wallet(customer.user_id)
    agent_wallet = wallet_service.create_wallet(agent.user_id)

    payment = Payment(
        reference_number=uuid.uuid4().hex,
        idempotency_key=uuid.uuid4().hex,
        customer_id=customer.user_id,
        agent_id=agent.user_id,
        service_id=service.service_id,
        account_identifier="acct-refund",
        bill_amount=Decimal("100.00"),
        service_fee=Decimal("2.50"),
        total_amount=Decimal("102.50"),
        current_state=PaymentState.INITIATED.value,
    )
    db_session.add(payment)
    db_session.flush()

    # Fund the customer wallet.
    ledger_service.top_up(
        customer_wallet.wallet_id,
        Decimal("102.50"),
    )

    # Hold the full payment amount.
    ledger_service.hold_funds(
        customer_wallet.wallet_id,
        payment.payment_id,
    )

    # Simulate a confirmed payment.
    payment.current_state = PaymentState.COMPLETED.value
    db_session.flush()

    # Settle the bill, service fee, and agent commission.
    ledger_service.settle_completed_payment(
        customer_wallet.wallet_id,
        payment.payment_id,
        agent_wallet_id=agent_wallet.wallet_id,
    )

    # Refund only the bill principal.
    entry = ledger_service.record_refund(
        customer_wallet.wallet_id,
        payment.payment_id,
        Decimal("100.00"),
        refund_request_id=uuid.uuid4(),
    )

    assert entry.entry_type == EntryType.REFUND.value
    assert entry.balance_bucket == BalanceBucket.AVAILABLE.value
    assert entry.direction == EntryDirection.CREDIT.value
    assert entry.amount == Decimal("100.00")

    customer_balances = wallet_service.get_balances(
        customer_wallet.wallet_id
    )
    assert customer_balances.available_balance == Decimal("100.00")
    assert customer_balances.held_balance == Decimal("0.00")

    # The service fee is not refunded.
    fee_entries = [
        e for e in ledger_service.list_entries(customer_wallet.wallet_id)
        if e.entry_type == EntryType.FEE.value
    ]
    assert len(fee_entries) == 1
    assert fee_entries[0].amount == Decimal("2.50")

    # The agent keeps the original 40% commission.
    agent_balances = wallet_service.get_balances(
        agent_wallet.wallet_id
    )
    assert agent_balances.available_balance == Decimal("1.00")


# ---------------------------------------------------------------------------
# 12 & 13. Duplicate operation prevention and ownership validation
# ---------------------------------------------------------------------------


def test_duplicate_payment_operations_are_rejected(db_session: Session) -> None:
    customer = _create_user(db_session)
    agent = _create_user(db_session, role=UserRole.AGENT)
    service = _create_service(db_session)
    wallet_service = WalletService(db_session)
    ledger_service = LedgerService(db_session)

    cw = wallet_service.create_wallet(customer.user_id)
    aw = wallet_service.create_wallet(agent.user_id)
    ledger_service.top_up(cw.wallet_id, Decimal("300.00"))

    p1 = _create_payment(
        db_session, customer.user_id, service.service_id, agent_id=agent.user_id
    )
    ledger_service.hold_funds(cw.wallet_id, p1.payment_id)
    with pytest.raises(DuplicateOperationError):
        ledger_service.hold_funds(cw.wallet_id, p1.payment_id)

    p1.current_state = PaymentState.COMPLETED.value
    db_session.flush()
    ledger_service.record_final_charge(cw.wallet_id, p1.payment_id)
    with pytest.raises(DuplicateOperationError):
        ledger_service.record_final_charge(cw.wallet_id, p1.payment_id)

    ledger_service.record_fee(cw.wallet_id, p1.payment_id)
    with pytest.raises(DuplicateOperationError):
        ledger_service.record_fee(cw.wallet_id, p1.payment_id)

    ledger_service.credit_agent_commission(aw.wallet_id, p1.payment_id)
    with pytest.raises(DuplicateOperationError):
        ledger_service.credit_agent_commission(aw.wallet_id, p1.payment_id)

    p2 = _create_payment(db_session, customer.user_id, service.service_id)
    ledger_service.hold_funds(cw.wallet_id, p2.payment_id)
    p2.current_state = PaymentState.FAILED.value
    db_session.flush()
    ledger_service.release_held_funds(cw.wallet_id, p2.payment_id)
    with pytest.raises(DuplicateOperationError):
        ledger_service.release_held_funds(cw.wallet_id, p2.payment_id)

    _assert_balances_match_ledger(wallet_service, cw.wallet_id)
    _assert_balances_match_ledger(wallet_service, aw.wallet_id)


def test_ownership_and_missing_payment_validation(db_session: Session) -> None:
    customer = _create_user(db_session, role=UserRole.CUSTOMER)
    other_customer = _create_user(db_session, role=UserRole.CUSTOMER)
    agent = _create_user(db_session, role=UserRole.AGENT)
    service = _create_service(db_session)
    wallet_service = WalletService(db_session)
    ledger_service = LedgerService(db_session)

    cw = wallet_service.create_wallet(customer.user_id)
    ow = wallet_service.create_wallet(other_customer.user_id)
    ledger_service.top_up(cw.wallet_id, Decimal("300.00"))
    ledger_service.top_up(ow.wallet_id, Decimal("300.00"))

    payment = _create_payment(
        db_session, customer.user_id, service.service_id, agent_id=agent.user_id
    )

    with pytest.raises(PaymentNotFoundError):
        ledger_service.hold_funds(cw.wallet_id, uuid.uuid4())
    with pytest.raises(OwnershipMismatchError):
        ledger_service.hold_funds(ow.wallet_id, payment.payment_id)

    ledger_service.hold_funds(cw.wallet_id, payment.payment_id)
    payment.current_state = PaymentState.FAILED.value
    db_session.flush()
    with pytest.raises(OwnershipMismatchError):
        ledger_service.release_held_funds(ow.wallet_id, payment.payment_id)

    payment.current_state = PaymentState.COMPLETED.value
    db_session.flush()
    with pytest.raises(OwnershipMismatchError):
        ledger_service.record_final_charge(ow.wallet_id, payment.payment_id)
    with pytest.raises(OwnershipMismatchError):
        ledger_service.record_fee(ow.wallet_id, payment.payment_id)
    with pytest.raises(OwnershipMismatchError):
        # Customer wallet must NOT receive agent commission.
        ledger_service.credit_agent_commission(cw.wallet_id, payment.payment_id)


# ---------------------------------------------------------------------------
# 14. Atomic rollback on mid-operation failure
# ---------------------------------------------------------------------------


def test_hold_rolls_back_atomically_when_second_entry_fails(
    db_session: Session,
) -> None:
    customer = _create_user(db_session)
    service = _create_service(db_session)
    wallet_service = WalletService(db_session)
    ledger_service = LedgerService(db_session)

    wallet = wallet_service.create_wallet(customer.user_id)
    ledger_service.top_up(wallet.wallet_id, Decimal("200.00"))
    payment = _create_payment(db_session, customer.user_id, service.service_id)
    db_session.commit()

    original_apply = ledger_service._apply_entry
    call_count = 0

    def _fail_on_second(*args: object, **kwargs: object) -> LedgerEntry:
        nonlocal call_count
        call_count += 1
        if call_count == 2:
            raise RuntimeError("simulated mid-operation failure")
        return original_apply(*args, **kwargs)  # type: ignore[arg-type]

    with patch.object(ledger_service, "_apply_entry", side_effect=_fail_on_second):
        with pytest.raises(RuntimeError, match="simulated mid-operation failure"):
            ledger_service.hold_funds(wallet.wallet_id, payment.payment_id)

    db_session.expire_all()
    balances = wallet_service.get_balances(wallet.wallet_id)
    assert balances.available_balance == Decimal("200.00")
    assert balances.held_balance == Decimal("0.00")
    assert len(ledger_service.list_entries(wallet.wallet_id)) == 1
    _assert_balances_match_ledger(wallet_service, wallet.wallet_id)


# ---------------------------------------------------------------------------
# 15. PostgreSQL concurrency integration tests (require TEST_DATABASE_URL)
# ---------------------------------------------------------------------------


def _cleanup_pg_test_rows(
    session_factory: sessionmaker[Session],
    *,
    wallet_id: uuid.UUID,
    payment_ids: list[uuid.UUID],
    service_id: uuid.UUID,
    biller_id: uuid.UUID,
    customer_id: uuid.UUID,
) -> None:
    """Remove committed rows created by concurrency tests in FK-safe order."""
    with session_factory() as cleanup:
        cleanup.query(LedgerEntry).filter(LedgerEntry.wallet_id == wallet_id).delete()
        cleanup.query(Payment).filter(Payment.payment_id.in_(payment_ids)).delete(
            synchronize_session=False
        )
        cleanup.query(Wallet).filter(Wallet.wallet_id == wallet_id).delete()
        cleanup.query(BillerService).filter(
            BillerService.service_id == service_id
        ).delete()
        cleanup.query(Biller).filter(Biller.biller_id == biller_id).delete()
        cleanup.query(User).filter(User.user_id == customer_id).delete()
        cleanup.commit()


@pytest.mark.integration
def test_postgresql_concurrent_holds_prevent_overdraft(
    pg_test_engine: Engine,
) -> None:
    """NFR-1 hard case 4: two concurrent Holds where balance covers only one."""
    Base.metadata.create_all(
        bind=pg_test_engine,
        tables=[
            User.__table__,
            Wallet.__table__,
            Biller.__table__,
            BillerService.__table__,
            Payment.__table__,
            LedgerEntry.__table__,
        ],
    )
    session_factory = sessionmaker(
        bind=pg_test_engine, autoflush=False, expire_on_commit=False
    )

    with session_factory() as setup_session:
        customer = _create_user(setup_session)
        service = _create_service(setup_session)
        wallet = WalletService(setup_session).create_wallet(customer.user_id)
        LedgerService(setup_session).top_up(wallet.wallet_id, Decimal("102.50"))
        p1 = _create_payment(setup_session, customer.user_id, service.service_id)
        p2 = _create_payment(setup_session, customer.user_id, service.service_id)
        wallet_id, p1_id, p2_id = wallet.wallet_id, p1.payment_id, p2.payment_id
        customer_id, service_id, biller_id = (
            customer.user_id,
            service.service_id,
            service.biller_id,
        )
        setup_session.commit()

    try:
        def _attempt_hold(payment_id: uuid.UUID) -> str:
            with session_factory() as worker_session:
                try:
                    LedgerService(worker_session).hold_funds(wallet_id, payment_id)
                    worker_session.commit()
                    return "ok"
                except InsufficientAvailableBalanceError:
                    worker_session.rollback()
                    return "insufficient"

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(_attempt_hold, [p1_id, p2_id]))

        assert sorted(results) == ["insufficient", "ok"]

        with session_factory() as verify_session:
            ws = WalletService(verify_session)
            balances = ws.get_balances(wallet_id)
            assert balances.available_balance == Decimal("0.00")
            assert balances.held_balance == Decimal("102.50")
            _assert_balances_match_ledger(ws, wallet_id)
    finally:
        _cleanup_pg_test_rows(
            session_factory,
            wallet_id=wallet_id,
            payment_ids=[p1_id, p2_id],
            service_id=service_id,
            biller_id=biller_id,
            customer_id=customer_id,
        )


@pytest.mark.integration
def test_postgresql_concurrent_duplicate_hold_prevented(
    pg_test_engine: Engine,
) -> None:
    """Two concurrent Holds for the same payment execute exactly once."""
    Base.metadata.create_all(
        bind=pg_test_engine,
        tables=[
            User.__table__,
            Wallet.__table__,
            Biller.__table__,
            BillerService.__table__,
            Payment.__table__,
            LedgerEntry.__table__,
        ],
    )
    session_factory = sessionmaker(
        bind=pg_test_engine, autoflush=False, expire_on_commit=False
    )

    with session_factory() as setup_session:
        customer = _create_user(setup_session)
        service = _create_service(setup_session)
        wallet = WalletService(setup_session).create_wallet(customer.user_id)
        LedgerService(setup_session).top_up(wallet.wallet_id, Decimal("500.00"))
        payment = _create_payment(setup_session, customer.user_id, service.service_id)
        wallet_id, payment_id = wallet.wallet_id, payment.payment_id
        customer_id, service_id, biller_id = (
            customer.user_id,
            service.service_id,
            service.biller_id,
        )
        setup_session.commit()

    try:
        def _attempt_hold(_idx: int) -> str:
            with session_factory() as worker_session:
                try:
                    LedgerService(worker_session).hold_funds(wallet_id, payment_id)
                    worker_session.commit()
                    return "ok"
                except DuplicateOperationError:
                    worker_session.rollback()
                    return "duplicate"

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(_attempt_hold, [0, 1]))

        assert sorted(results) == ["duplicate", "ok"]

        with session_factory() as verify_session:
            ws = WalletService(verify_session)
            balances = ws.get_balances(wallet_id)
            assert balances.available_balance == Decimal("397.50")
            assert balances.held_balance == Decimal("102.50")
            _assert_balances_match_ledger(ws, wallet_id)
    finally:
        _cleanup_pg_test_rows(
            session_factory,
            wallet_id=wallet_id,
            payment_ids=[payment_id],
            service_id=service_id,
            biller_id=biller_id,
            customer_id=customer_id,
        )


@pytest.mark.integration
def test_postgresql_concurrent_same_idempotency_key_creates_one_payment(
    pg_test_engine: Engine,
) -> None:
    """Two concurrent identical payment requests create and charge once."""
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
        ],
    )

    session_factory = sessionmaker(
        bind=pg_test_engine,
        autoflush=False,
        expire_on_commit=False,
    )

    with session_factory() as setup_session:
        customer = _create_user(setup_session)
        service = _create_service(setup_session)
        wallet = WalletService(setup_session).create_wallet(customer.user_id)

        LedgerService(setup_session).top_up(
            wallet.wallet_id, Decimal("500.00")
        )

        customer_id = customer.user_id
        wallet_id = wallet.wallet_id
        service_id = service.service_id
        biller_id = service.biller_id

        setup_session.commit()

    adapter_calls = 0
    adapter_lock = Lock()

    class RecordingAdapter:
        def pay(self, **kwargs) -> str:
            nonlocal adapter_calls
            with adapter_lock:
                adapter_calls += 1
            return PaymentState.COMPLETED.value

    data = SimpleNamespace(
        service_id=service_id,
        account_identifier="MTR-12345678",
        bill_amount=Decimal("100.00"),
        idempotency_key=f"concurrent-idem-{uuid.uuid4().hex}",
        agent_id=None,
    )

    try:
        def _attempt_payment(_idx: int) -> tuple:
            with session_factory() as worker_session:
                payment = PaymentService(
                    worker_session,
                    adapter=RecordingAdapter(),
                ).create_payment(
                    customer_id=customer_id,
                    data=data,
                )
                result = (
                    payment.payment_id,
                    payment.current_state,
                    payment.total_amount,
                )
                worker_session.commit()
                return result

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(_attempt_payment, [0, 1]))

        # The repeat request gets the same payment. It may still be in progress.
        assert results[0][0] == results[1][0]
        assert results[0][2] == results[1][2]
        states = {results[0][1], results[1][1]}
        assert PaymentState.COMPLETED.value in states
        assert states <= {
            PaymentState.COMPLETED.value,
            PaymentState.SENT_TO_BILLER.value,
        }
        assert results[0][2] == Decimal("102.50")
        assert adapter_calls == 1

        with session_factory() as verify_session:
            payments = verify_session.query(Payment).filter(
                Payment.customer_id == customer_id,
                Payment.idempotency_key == data.idempotency_key,
            ).all()

            assert len(payments) == 1

            payment_id = payments[0].payment_id

            entries = verify_session.query(LedgerEntry).filter(
                LedgerEntry.payment_id == payment_id
            ).all()

            assert len(entries) == 4

            balances = WalletService(verify_session).get_balances(wallet_id)

            assert balances.available_balance == Decimal("397.50")
            assert balances.held_balance == Decimal("0.00")

    finally:
        with session_factory() as cleanup:
            payment_ids = [
                row.payment_id
                for row in cleanup.query(Payment).filter(
                    Payment.customer_id == customer_id,
                    Payment.idempotency_key == data.idempotency_key,
                ).all()
            ]

            cleanup.query(PaymentStateHistory).filter(
                PaymentStateHistory.payment_id.in_(payment_ids)
            ).delete(synchronize_session=False)

            cleanup.commit()

        _cleanup_pg_test_rows(
            session_factory,
            wallet_id=wallet_id,
            payment_ids=payment_ids,
            service_id=service_id,
            biller_id=biller_id,
            customer_id=customer_id,
        )

@pytest.mark.integration
def test_postgresql_concurrent_velocity_limit_blocks_sixth_attempt(
    pg_test_engine: Engine,
) -> None:
    """Two concurrent payment requests cannot exceed five attempts per minute."""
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

    with session_factory() as setup_session:
        customer = _create_user(setup_session)
        customer.account_status = AccountStatus.ACTIVE.value
        customer.blocked_until = None

        service = _create_service(setup_session)

        wallet = WalletService(setup_session).create_wallet(customer.user_id)
        LedgerService(setup_session).top_up(
            wallet.wallet_id,
            Decimal("1000.00"),
        )

        # Four existing payment attempts within the rolling 60-second window.
        seed_payments = [
            _create_payment(
                setup_session,
                customer.user_id,
                service.service_id,
                bill_amount=Decimal("5.00"),
            )
            for _ in range(4)
        ]

        customer_id = customer.user_id
        wallet_id = wallet.wallet_id
        service_id = service.service_id
        biller_id = service.biller_id
        seed_payment_ids = [payment.payment_id for payment in seed_payments]

        setup_session.commit()

    try:
        def _attempt_payment(index: int) -> str:
            with session_factory() as worker_session:
                data = SimpleNamespace(
                    service_id=service_id,
                    account_identifier=f"TEST-VELOCITY-{index}",
                    bill_amount=Decimal("5.00"),
                    idempotency_key=f"velocity-concurrent-{uuid.uuid4().hex}",
                    agent_id=None,
                )

                try:
                    payment = PaymentService(worker_session).create_payment(
                        customer_id=customer_id,
                        data=data,
                        adapter_result=PaymentState.COMPLETED.value,
                    )
                    worker_session.commit()
                    return "completed"

                except VelocityLimitExceededError:
                    # Persist the block before treating the request as rejected.
                    worker_session.commit()
                    return "blocked"

                except Exception:
                    worker_session.rollback()
                    raise

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(_attempt_payment, [1, 2]))

        assert sorted(results) == ["blocked", "completed"]

        with session_factory() as verify_session:
            customer = verify_session.get(User, customer_id)

            assert customer is not None
            assert customer.account_status == AccountStatus.BLOCKED.value
            assert customer.blocked_until is not None

            blocked_until = customer.blocked_until
            if blocked_until.tzinfo is None:
                blocked_until = blocked_until.replace(tzinfo=timezone.utc)

            seconds_remaining = (
                blocked_until - datetime.now(timezone.utc)
            ).total_seconds()

            assert 9 * 60 <= seconds_remaining <= 10 * 60

            # Four seeded attempts + exactly one accepted concurrent payment.
            payment_count = (
                verify_session.query(Payment)
                .filter(Payment.customer_id == customer_id)
                .count()
            )
            assert payment_count == 5

            completed_count = (
                verify_session.query(Payment)
                .filter(
                    Payment.customer_id == customer_id,
                    Payment.current_state == PaymentState.COMPLETED.value,
                )
                .count()
            )
            assert completed_count == 1

            wallet_service = WalletService(verify_session)
            _assert_balances_match_ledger(wallet_service, wallet_id)

    finally:
        # Clean all rows created for this unique test customer in FK-safe order.
        with session_factory() as cleanup:
            payment_ids = [
                row[0]
                for row in cleanup.query(Payment.payment_id)
                .filter(Payment.customer_id == customer_id)
                .all()
            ]

            if payment_ids:
                cleanup.query(PaymentStateHistory).filter(
                    PaymentStateHistory.payment_id.in_(payment_ids)
                ).delete(synchronize_session=False)

            cleanup.query(LedgerEntry).filter(
                LedgerEntry.wallet_id == wallet_id
            ).delete(synchronize_session=False)

            cleanup.query(Payment).filter(
                Payment.customer_id == customer_id
            ).delete(synchronize_session=False)

            cleanup.query(Wallet).filter(
                Wallet.wallet_id == wallet_id
            ).delete(synchronize_session=False)

            cleanup.query(BillerService).filter(
                BillerService.service_id == service_id
            ).delete(synchronize_session=False)

            cleanup.query(Biller).filter(
                Biller.biller_id == biller_id
            ).delete(synchronize_session=False)

            cleanup.query(User).filter(
                User.user_id == customer_id
            ).delete(synchronize_session=False)

            cleanup.commit()
