import uuid
from collections.abc import Generator
from decimal import Decimal

import pytest
from sqlalchemy import (
    CheckConstraint,
    ForeignKeyConstraint,
    Numeric,
    create_engine,
    event,
)
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.schema import CreateTable

from app.core.base import Base
from app.modules.billers.models import (
    Biller,
    BillerService,
    ProtocolType,
    ServiceCategory,
)
from app.modules.payments.models import Payment
from app.modules.users.models import User, UserRole
from app.modules.wallets.models import (
    BalanceBucket,
    EntryDirection,
    EntryType,
    LedgerEntry,
    Wallet,
)


@pytest.fixture
def db_session() -> Generator[Session, None, None]:
    """Provide an isolated in-memory SQLite session with foreign keys enabled."""
    engine = create_engine("sqlite:///:memory:")

    @event.listens_for(engine, "connect")
    def _enable_sqlite_fks(dbapi_connection: object, _record: object) -> None:
        cursor = dbapi_connection.cursor()  # type: ignore[attr-defined]
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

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


def _create_user_and_wallet(session: Session) -> tuple[User, Wallet]:
    token = uuid.uuid4().hex[:8]
    user = User(
        full_name=f"User {token}",
        email=f"user-{token}@example.com",
        phone_number=f"+2010{uuid.uuid4().int % 100_000_000:08d}",
        password_hash="$argon2id$v=19$example-hash",
        role=UserRole.CUSTOMER,
    )
    session.add(user)
    session.flush()

    wallet = Wallet(user_id=user.user_id)
    session.add(wallet)
    session.flush()
    return user, wallet


def _create_payment(session: Session, customer_id: uuid.UUID) -> Payment:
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

    payment = Payment(
        reference_number=f"PL-{token}",
        idempotency_key=f"idem-{token}",
        customer_id=customer_id,
        service_id=service.service_id,
        account_identifier="MTR-12345678",
        bill_amount=Decimal("100.00"),
        service_fee=Decimal("2.50"),
        total_amount=Decimal("102.50"),
    )
    session.add(payment)
    session.flush()
    return payment


def _make_entry(wallet_id: uuid.UUID, **overrides: object) -> LedgerEntry:
    data: dict[str, object] = {
        "wallet_id": wallet_id,
        "entry_type": EntryType.TOP_UP,
        "amount": Decimal("100.00"),
        "balance_bucket": BalanceBucket.AVAILABLE,
        "direction": EntryDirection.CREDIT,
    }
    data.update(overrides)
    return LedgerEntry(**data)


def test_ledger_entry_registered_in_base_metadata_with_expected_schema() -> None:
    assert "ledger_entries" in Base.metadata.tables

    table = Base.metadata.tables["ledger_entries"]
    assert set(table.columns.keys()) == {
        "entry_id",
        "wallet_id",
        "payment_id",
        "entry_type",
        "amount",
        "balance_bucket",
        "direction",
        "description",
        "created_at",
    }
    assert [col.name for col in table.primary_key.columns] == ["entry_id"]

    assert table.c.payment_id.nullable is True
    assert table.c.description.nullable is True
    for col_name in (
        "wallet_id",
        "entry_type",
        "amount",
        "balance_bucket",
        "direction",
        "created_at",
    ):
        assert table.c[col_name].nullable is False

    amount_type = table.c.amount.type
    assert isinstance(amount_type, Numeric)
    assert amount_type.precision == 12
    assert amount_type.scale == 2
    assert amount_type.asdecimal is True

    fk_names = {
        c.name for c in table.constraints if isinstance(c, ForeignKeyConstraint)
    }
    assert {
        "fk_ledger_entries_wallet_id_wallets",
        "fk_ledger_entries_payment_id_payments",
    } <= fk_names

    check_names = {
        c.name for c in table.constraints if isinstance(c, CheckConstraint)
    }
    assert {
        "ck_ledger_entries_entry_type",
        "ck_ledger_entries_amount",
        "ck_ledger_entries_balance_bucket",
        "ck_ledger_entries_direction",
        "ck_ledger_entries_movement_rule",
        "ck_ledger_entries_payment_id",
    } <= check_names


def test_ledger_entry_postgresql_ddl_compilation() -> None:
    ddl = str(CreateTable(LedgerEntry.__table__).compile(dialect=postgresql.dialect()))
    assert "entry_id UUID NOT NULL" in ddl
    assert "wallet_id UUID NOT NULL" in ddl
    assert "payment_id UUID" in ddl
    assert "entry_type VARCHAR(20) NOT NULL" in ddl
    assert "amount NUMERIC(12, 2) NOT NULL" in ddl
    assert "balance_bucket VARCHAR(20) NOT NULL" in ddl
    assert "direction VARCHAR(10) NOT NULL" in ddl
    assert "description VARCHAR(255)" in ddl
    assert "created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL" in ddl
    assert "CONSTRAINT pk_ledger_entries PRIMARY KEY (entry_id)" in ddl
    assert (
        "CONSTRAINT ck_ledger_entries_entry_type CHECK (entry_type IN ("
        "'TopUp', 'Hold', 'Release', 'FinalCharge', 'Fee', 'Commission', 'Refund'))"
        in ddl
    )
    assert "CONSTRAINT ck_ledger_entries_amount CHECK (amount > 0)" in ddl
    assert (
        "CONSTRAINT ck_ledger_entries_balance_bucket CHECK "
        "(balance_bucket IN ('Available', 'Held'))" in ddl
    )
    assert (
        "CONSTRAINT ck_ledger_entries_direction CHECK "
        "(direction IN ('CREDIT', 'DEBIT'))" in ddl
    )
    assert "CONSTRAINT ck_ledger_entries_movement_rule CHECK" in ddl
    assert (
        "(entry_type = 'TopUp' AND balance_bucket = 'Available' AND direction = 'CREDIT')"
        in ddl
    )
    assert (
        "(entry_type = 'Hold' AND balance_bucket = 'Available' AND direction = 'DEBIT')"
        in ddl
    )
    assert (
        "(entry_type = 'Hold' AND balance_bucket = 'Held' AND direction = 'CREDIT')"
        in ddl
    )
    assert (
        "(entry_type = 'Release' AND balance_bucket = 'Held' AND direction = 'DEBIT')"
        in ddl
    )
    assert (
        "(entry_type = 'Release' AND balance_bucket = 'Available' AND direction = 'CREDIT')"
        in ddl
    )
    assert (
        "(entry_type = 'FinalCharge' AND balance_bucket = 'Held' AND direction = 'DEBIT')"
        in ddl
    )
    assert (
        "(entry_type = 'Fee' AND balance_bucket = 'Held' AND direction = 'DEBIT')"
        in ddl
    )
    assert (
        "(entry_type = 'Commission' AND balance_bucket = 'Available' AND direction = 'CREDIT')"
        in ddl
    )
    assert "CONSTRAINT ck_ledger_entries_payment_id CHECK" in ddl
    assert "(entry_type = 'TopUp' AND payment_id IS NULL)" in ddl
    assert (
        "(entry_type IN ('Hold', 'Release', 'FinalCharge', 'Fee', 'Commission', 'Refund') "
        "AND payment_id IS NOT NULL)" in ddl
    )
    assert "(entry_type = 'Refund' AND balance_bucket = 'Available' AND direction = 'CREDIT')" in ddl
    assert (
        "CONSTRAINT fk_ledger_entries_wallet_id_wallets FOREIGN KEY(wallet_id) "
        "REFERENCES wallets (wallet_id)" in ddl
    )
    assert (
        "CONSTRAINT fk_ledger_entries_payment_id_payments FOREIGN KEY(payment_id) "
        "REFERENCES payments (payment_id)" in ddl
    )


def test_ledger_entry_uuid_generation_and_cash_topup_without_payment(
    db_session: Session,
) -> None:
    _, wallet = _create_user_and_wallet(db_session)
    e1 = _make_entry(wallet.wallet_id, description="Agent cash top-up")
    e2 = _make_entry(wallet.wallet_id, amount=Decimal("50.00"))
    db_session.add_all([e1, e2])
    db_session.commit()

    db_session.expire_all()
    loaded = db_session.get(LedgerEntry, e1.entry_id)
    assert loaded is not None
    assert isinstance(loaded.entry_id, uuid.UUID)
    assert loaded.entry_id.version == 4
    assert e1.entry_id != e2.entry_id
    assert loaded.payment_id is None
    assert loaded.payment is None
    assert loaded.wallet.wallet_id == wallet.wallet_id
    assert loaded.entry_type == EntryType.TOP_UP
    assert loaded.balance_bucket == BalanceBucket.AVAILABLE
    assert loaded.direction == EntryDirection.CREDIT
    assert loaded.description == "Agent cash top-up"
    assert loaded.created_at is not None


def test_ledger_entry_bill_payment_with_payment_reference(db_session: Session) -> None:
    user, wallet = _create_user_and_wallet(db_session)
    payment = _create_payment(db_session, user.user_id)

    entry = _make_entry(
        wallet.wallet_id,
        payment_id=payment.payment_id,
        entry_type=EntryType.HOLD,
        amount=Decimal("102.50"),
        balance_bucket=BalanceBucket.HELD,
        direction=EntryDirection.CREDIT,
        description="Hold funds for bill payment",
    )
    db_session.add(entry)
    db_session.commit()

    db_session.expire_all()
    loaded = db_session.get(LedgerEntry, entry.entry_id)
    assert loaded is not None
    assert loaded.payment_id == payment.payment_id
    assert loaded.payment is not None
    assert loaded.payment.payment_id == payment.payment_id
    assert loaded.wallet.wallet_id == wallet.wallet_id


def test_ledger_entry_preserves_decimal_precision(db_session: Session) -> None:
    _, wallet = _create_user_and_wallet(db_session)
    entry = _make_entry(wallet.wallet_id, amount=Decimal("12345.67"))
    db_session.add(entry)
    db_session.commit()

    db_session.expire_all()
    loaded = db_session.get(LedgerEntry, entry.entry_id)
    assert loaded is not None
    assert isinstance(loaded.amount, Decimal)
    assert loaded.amount == Decimal("12345.67")


@pytest.mark.parametrize("invalid_amount", [Decimal("0.00"), Decimal("-10.00")])
def test_ledger_entry_rejects_non_positive_amounts(
    db_session: Session, invalid_amount: Decimal
) -> None:
    _, wallet = _create_user_and_wallet(db_session)
    db_session.add(_make_entry(wallet.wallet_id, amount=invalid_amount))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


@pytest.mark.parametrize(
    "entry_type,bucket,direction",
    [
        (EntryType.TOP_UP, BalanceBucket.AVAILABLE, EntryDirection.CREDIT),
        (EntryType.HOLD, BalanceBucket.AVAILABLE, EntryDirection.DEBIT),
        (EntryType.HOLD, BalanceBucket.HELD, EntryDirection.CREDIT),
        (EntryType.RELEASE, BalanceBucket.HELD, EntryDirection.DEBIT),
        (EntryType.RELEASE, BalanceBucket.AVAILABLE, EntryDirection.CREDIT),
        (EntryType.FINAL_CHARGE, BalanceBucket.HELD, EntryDirection.DEBIT),
        (EntryType.FEE, BalanceBucket.HELD, EntryDirection.DEBIT),
        (EntryType.COMMISSION, BalanceBucket.AVAILABLE, EntryDirection.CREDIT),
    ],
)
def test_ledger_entry_accepts_approved_movement_combinations(
    db_session: Session,
    entry_type: EntryType,
    bucket: BalanceBucket,
    direction: EntryDirection,
) -> None:
    user, wallet = _create_user_and_wallet(db_session)
    payment_id = (
        None
        if entry_type is EntryType.TOP_UP
        else _create_payment(db_session, user.user_id).payment_id
    )
    entry = _make_entry(
        wallet.wallet_id,
        payment_id=payment_id,
        entry_type=entry_type,
        balance_bucket=bucket,
        direction=direction,
    )
    db_session.add(entry)
    db_session.commit()
    assert entry.entry_type == entry_type.value
    assert entry.balance_bucket == bucket.value
    assert entry.direction == direction.value


def test_ledger_entry_topup_with_null_payment_id_accepted(db_session: Session) -> None:
    _, wallet = _create_user_and_wallet(db_session)
    entry = _make_entry(
        wallet.wallet_id,
        payment_id=None,
        entry_type=EntryType.TOP_UP,
        balance_bucket=BalanceBucket.AVAILABLE,
        direction=EntryDirection.CREDIT,
    )
    db_session.add(entry)
    db_session.commit()
    assert entry.payment_id is None


def test_ledger_entry_topup_with_payment_id_rejected(db_session: Session) -> None:
    user, wallet = _create_user_and_wallet(db_session)
    payment = _create_payment(db_session, user.user_id)
    db_session.add(
        _make_entry(
            wallet.wallet_id,
            payment_id=payment.payment_id,
            entry_type=EntryType.TOP_UP,
            balance_bucket=BalanceBucket.AVAILABLE,
            direction=EntryDirection.CREDIT,
        )
    )
    with pytest.raises(IntegrityError, match="CHECK constraint failed"):
        db_session.commit()
    db_session.rollback()


@pytest.mark.parametrize(
    "entry_type,bucket,direction",
    [
        (EntryType.HOLD, BalanceBucket.AVAILABLE, EntryDirection.DEBIT),
        (EntryType.RELEASE, BalanceBucket.HELD, EntryDirection.DEBIT),
        (EntryType.FINAL_CHARGE, BalanceBucket.HELD, EntryDirection.DEBIT),
        (EntryType.FEE, BalanceBucket.HELD, EntryDirection.DEBIT),
        (EntryType.COMMISSION, BalanceBucket.AVAILABLE, EntryDirection.CREDIT),
    ],
)
def test_ledger_entry_payment_linked_types_require_payment_id(
    db_session: Session,
    entry_type: EntryType,
    bucket: BalanceBucket,
    direction: EntryDirection,
) -> None:
    _, wallet = _create_user_and_wallet(db_session)
    db_session.add(
        _make_entry(
            wallet.wallet_id,
            payment_id=None,
            entry_type=entry_type,
            balance_bucket=bucket,
            direction=direction,
        )
    )
    with pytest.raises(IntegrityError, match="CHECK constraint failed"):
        db_session.commit()
    db_session.rollback()


@pytest.mark.parametrize(
    "entry_type,bucket,direction",
    [
        (EntryType.HOLD, BalanceBucket.AVAILABLE, EntryDirection.DEBIT),
        (EntryType.RELEASE, BalanceBucket.HELD, EntryDirection.DEBIT),
        (EntryType.FINAL_CHARGE, BalanceBucket.HELD, EntryDirection.DEBIT),
        (EntryType.FEE, BalanceBucket.HELD, EntryDirection.DEBIT),
        (EntryType.COMMISSION, BalanceBucket.AVAILABLE, EntryDirection.CREDIT),
    ],
)
def test_ledger_entry_payment_linked_types_accept_valid_payment_id(
    db_session: Session,
    entry_type: EntryType,
    bucket: BalanceBucket,
    direction: EntryDirection,
) -> None:
    user, wallet = _create_user_and_wallet(db_session)
    payment = _create_payment(db_session, user.user_id)
    entry = _make_entry(
        wallet.wallet_id,
        payment_id=payment.payment_id,
        entry_type=entry_type,
        balance_bucket=bucket,
        direction=direction,
    )
    db_session.add(entry)
    db_session.commit()
    assert entry.payment_id == payment.payment_id


def test_ledger_entry_refund_is_available_credit_and_requires_payment(
    db_session: Session,
) -> None:
    user, wallet = _create_user_and_wallet(db_session)
    payment = _create_payment(db_session, user.user_id)
    db_session.add(
        _make_entry(
            wallet.wallet_id,
            payment_id=payment.payment_id,
            entry_type=EntryType.REFUND,
            balance_bucket=BalanceBucket.AVAILABLE,
            direction=EntryDirection.CREDIT,
        )
    )
    db_session.commit()

    invalid = _make_entry(
        wallet.wallet_id,
        entry_type=EntryType.REFUND,
        balance_bucket=BalanceBucket.AVAILABLE,
        direction=EntryDirection.CREDIT,
    )
    db_session.add(invalid)
    with pytest.raises(IntegrityError, match="CHECK constraint failed"):
        db_session.commit()
    db_session.rollback()


@pytest.mark.parametrize(
    "entry_type,bucket,direction",
    [
        (EntryType.HOLD, BalanceBucket.AVAILABLE, EntryDirection.CREDIT),
        (EntryType.HOLD, BalanceBucket.HELD, EntryDirection.DEBIT),
        (EntryType.TOP_UP, BalanceBucket.HELD, EntryDirection.CREDIT),
        (EntryType.FINAL_CHARGE, BalanceBucket.AVAILABLE, EntryDirection.DEBIT),
        (EntryType.FEE, BalanceBucket.AVAILABLE, EntryDirection.DEBIT),
        (EntryType.COMMISSION, BalanceBucket.HELD, EntryDirection.CREDIT),
    ],
)
def test_ledger_entry_rejects_invalid_movement_combinations(
    db_session: Session,
    entry_type: EntryType,
    bucket: BalanceBucket,
    direction: EntryDirection,
) -> None:
    _, wallet = _create_user_and_wallet(db_session)
    db_session.add(
        _make_entry(
            wallet.wallet_id,
            entry_type=entry_type,
            balance_bucket=bucket,
            direction=direction,
        )
    )
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_ledger_entry_rejects_disallowed_entry_type(db_session: Session) -> None:
    _, wallet = _create_user_and_wallet(db_session)
    db_session.add(_make_entry(wallet.wallet_id, entry_type="Transfer"))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_ledger_entry_rejects_disallowed_balance_bucket(db_session: Session) -> None:
    _, wallet = _create_user_and_wallet(db_session)
    db_session.add(_make_entry(wallet.wallet_id, balance_bucket="Pending"))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_ledger_entry_rejects_disallowed_direction(db_session: Session) -> None:
    _, wallet = _create_user_and_wallet(db_session)
    db_session.add(_make_entry(wallet.wallet_id, direction="credit"))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_ledger_entry_enforces_wallet_fk(db_session: Session) -> None:
    db_session.add(_make_entry(uuid.uuid4()))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_ledger_entry_enforces_payment_fk(db_session: Session) -> None:
    _, wallet = _create_user_and_wallet(db_session)
    db_session.add(
        _make_entry(
            wallet.wallet_id,
            payment_id=uuid.uuid4(),
            entry_type=EntryType.HOLD,
            balance_bucket=BalanceBucket.HELD,
            direction=EntryDirection.CREDIT,
        )
    )
    with pytest.raises(IntegrityError, match="FOREIGN KEY constraint failed"):
        db_session.commit()
    db_session.rollback()


@pytest.mark.parametrize(
    "missing_field",
    ["wallet_id", "entry_type", "amount", "balance_bucket", "direction"],
)
def test_ledger_entry_requires_non_nullable_fields(
    db_session: Session, missing_field: str
) -> None:
    _, wallet = _create_user_and_wallet(db_session)
    kwargs: dict[str, object] = {
        "wallet_id": wallet.wallet_id,
        "entry_type": EntryType.TOP_UP,
        "amount": Decimal("25.00"),
        "balance_bucket": BalanceBucket.AVAILABLE,
        "direction": EntryDirection.CREDIT,
    }
    kwargs.pop(missing_field)
    db_session.add(LedgerEntry(**kwargs))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()
