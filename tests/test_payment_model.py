import uuid
from collections.abc import Generator
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from sqlalchemy import (
    CheckConstraint,
    ForeignKeyConstraint,
    Numeric,
    UniqueConstraint,
    create_engine,
    event,
)
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.schema import CreateIndex, CreateTable

from app.core.base import Base
from app.modules.billers.models import (
    Biller,
    BillerService,
    ProtocolType,
    ServiceCategory,
)
from app.modules.payments.models import Payment, PaymentState
from app.modules.users.models import User, UserRole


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
            Biller.__table__,
            BillerService.__table__,
            Payment.__table__,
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


def _create_user(
    session: Session,
    *,
    role: UserRole = UserRole.CUSTOMER,
) -> User:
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


def _make_payment(
    customer_id: uuid.UUID,
    service_id: uuid.UUID,
    **overrides: object,
) -> Payment:
    token = uuid.uuid4().hex[:10]
    data: dict[str, object] = {
        "reference_number": f"PL-{token}",
        "idempotency_key": f"idem-{token}",
        "customer_id": customer_id,
        "service_id": service_id,
        "account_identifier": "MTR-12345678",
        "bill_amount": Decimal("100.00"),
        "service_fee": Decimal("2.50"),
        "total_amount": Decimal("102.50"),
    }
    data.update(overrides)
    return Payment(**data)


def test_payment_registered_in_base_metadata_with_expected_schema() -> None:
    assert "payments" in Base.metadata.tables

    table = Base.metadata.tables["payments"]
    assert set(table.columns.keys()) == {
        "payment_id",
        "reference_number",
        "idempotency_key",
        "customer_id",
        "agent_id",
        "service_id",
        "account_identifier",
        "bill_amount",
        "service_fee",
        "total_amount",
        "current_state",
        "retry_count",
        "created_at",
        "updated_at",
        "next_retry_at",
    }
    assert len(table.columns) == 15
    assert [col.name for col in table.primary_key.columns] == ["payment_id"]
    assert table.c.agent_id.nullable is True

    for col_name in (
        "reference_number",
        "idempotency_key",
        "customer_id",
        "service_id",
        "account_identifier",
        "bill_amount",
        "service_fee",
        "total_amount",
        "current_state",
        "retry_count",
        "created_at",
        "updated_at",
    ):
        assert table.c[col_name].nullable is False

    for money_col in ("bill_amount", "service_fee", "total_amount"):
        col_type = table.c[money_col].type
        assert isinstance(col_type, Numeric)
        assert col_type.precision == 12
        assert col_type.scale == 2
        assert col_type.asdecimal is True

    unique_names = {
        c.name for c in table.constraints if isinstance(c, UniqueConstraint)
    }
    assert {
        "uq_payments_reference_number",
        "uq_payments_customer_id_idempotency_key",
    } <= unique_names

    fk_names = {
        c.name for c in table.constraints if isinstance(c, ForeignKeyConstraint)
    }
    assert {
        "fk_payments_customer_id_users",
        "fk_payments_agent_id_users",
        "fk_payments_service_id_biller_services",
    } <= fk_names

    check_names = {
        c.name for c in table.constraints if isinstance(c, CheckConstraint)
    }
    assert {
        "ck_payments_current_state",
        "ck_payments_bill_amount",
        "ck_payments_service_fee",
        "ck_payments_total_amount",
        "ck_payments_retry_count",
    } <= check_names

    indexes = {idx.name: idx for idx in table.indexes}
    assert "ix_payments_customer_id_created_at" in indexes
    lookup_index = indexes["ix_payments_customer_id_created_at"]
    assert lookup_index.unique is False
    assert [col.name for col in lookup_index.columns] == ["customer_id", "created_at"]


def test_payment_postgresql_ddl_compilation() -> None:
    dialect = postgresql.dialect()
    ddl = str(CreateTable(Payment.__table__).compile(dialect=dialect))

    assert "payment_id UUID NOT NULL" in ddl
    assert "reference_number VARCHAR(64) NOT NULL" in ddl
    assert "idempotency_key VARCHAR(255) NOT NULL" in ddl
    assert "customer_id UUID NOT NULL" in ddl
    assert "agent_id UUID" in ddl
    assert "service_id UUID NOT NULL" in ddl
    assert "account_identifier VARCHAR(100) NOT NULL" in ddl
    assert "bill_amount NUMERIC(12, 2) NOT NULL" in ddl
    assert "service_fee NUMERIC(12, 2) NOT NULL" in ddl
    assert "total_amount NUMERIC(12, 2) NOT NULL" in ddl
    assert "current_state VARCHAR(20) DEFAULT 'Initiated' NOT NULL" in ddl
    assert "retry_count INTEGER DEFAULT '0' NOT NULL" in ddl
    assert "created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL" in ddl
    assert "updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL" in ddl
    assert "CONSTRAINT pk_payments PRIMARY KEY (payment_id)" in ddl
    assert "CONSTRAINT uq_payments_reference_number UNIQUE (reference_number)" in ddl
    assert (
        "CONSTRAINT uq_payments_customer_id_idempotency_key "
        "UNIQUE (customer_id, idempotency_key)" in ddl
    )
    assert (
        "CONSTRAINT fk_payments_customer_id_users FOREIGN KEY(customer_id) "
        "REFERENCES users (user_id)" in ddl
    )
    assert (
        "CONSTRAINT fk_payments_agent_id_users FOREIGN KEY(agent_id) "
        "REFERENCES users (user_id)" in ddl
    )
    assert (
        "CONSTRAINT fk_payments_service_id_biller_services FOREIGN KEY(service_id) "
        "REFERENCES biller_services (service_id)" in ddl
    )
    assert (
        "CONSTRAINT ck_payments_current_state CHECK (current_state IN ("
        "'Initiated', 'FundsHeld', 'Rejected', 'SentToBiller', "
        "'Completed', 'Failed', 'Unknown', 'Refunded'))" in ddl
    )
    assert "CONSTRAINT ck_payments_bill_amount CHECK (bill_amount > 0)" in ddl
    assert "CONSTRAINT ck_payments_service_fee CHECK (service_fee >= 0)" in ddl
    assert (
        "CONSTRAINT ck_payments_total_amount CHECK "
        "(total_amount = bill_amount + service_fee)" in ddl
    )
    assert "CONSTRAINT ck_payments_retry_count CHECK (retry_count >= 0)" in ddl

    lookup_index = next(
        idx
        for idx in Payment.__table__.indexes
        if idx.name == "ix_payments_customer_id_created_at"
    )
    index_ddl = str(CreateIndex(lookup_index).compile(dialect=dialect))
    assert (
        index_ddl
        == "CREATE INDEX ix_payments_customer_id_created_at "
        "ON payments (customer_id, created_at)"
    )


def test_payment_uuid_generation_and_defaults(db_session: Session) -> None:
    customer = _create_user(db_session)
    service = _create_service(db_session)

    p1 = _make_payment(customer.user_id, service.service_id)
    p2 = _make_payment(customer.user_id, service.service_id)
    db_session.add_all([p1, p2])
    db_session.commit()

    assert isinstance(p1.payment_id, uuid.UUID)
    assert p1.payment_id.version == 4
    assert isinstance(p2.payment_id, uuid.UUID)
    assert p2.payment_id.version == 4
    assert p1.payment_id != p2.payment_id

    assert p1.agent_id is None
    assert p1.current_state == PaymentState.INITIATED
    assert p1.retry_count == 0
    assert p1.created_at is not None
    assert p1.updated_at is not None
    assert p1.created_at.tzinfo is not None
    assert p1.updated_at.tzinfo is not None


def test_payment_state_enum_has_exact_eight_states() -> None:
    assert [state.value for state in PaymentState] == [
        "Initiated",
        "FundsHeld",
        "Rejected",
        "SentToBiller",
        "Completed",
        "Failed",
        "Unknown",
        "Refunded",
    ]


@pytest.mark.parametrize("state", list(PaymentState))
def test_payment_accepts_allowed_states(
    db_session: Session, state: PaymentState
) -> None:
    customer = _create_user(db_session)
    service = _create_service(db_session)
    payment = _make_payment(
        customer.user_id,
        service.service_id,
        current_state=state,
    )
    db_session.add(payment)
    db_session.commit()
    assert payment.current_state == state.value


def test_payment_rejects_disallowed_state(db_session: Session) -> None:
    customer = _create_user(db_session)
    service = _create_service(db_session)
    db_session.add(
        _make_payment(customer.user_id, service.service_id, current_state="Cancelled")
    )
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_payment_reference_number_must_be_unique(db_session: Session) -> None:
    customer = _create_user(db_session)
    service = _create_service(db_session)
    db_session.add(
        _make_payment(customer.user_id, service.service_id, reference_number="PL-DUP-1")
    )
    db_session.commit()

    db_session.add(
        _make_payment(customer.user_id, service.service_id, reference_number="PL-DUP-1")
    )
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_payment_reference_number_is_case_sensitive(db_session: Session) -> None:
    """Verify reference_number uniqueness is case-sensitive per ID-08."""
    customer = _create_user(db_session)
    service = _create_service(db_session)

    p1 = _make_payment(customer.user_id, service.service_id, reference_number="PL-CASE-1")
    p2 = _make_payment(customer.user_id, service.service_id, reference_number="pl-case-1")
    db_session.add_all([p1, p2])
    db_session.commit()

    assert p1.payment_id != p2.payment_id
    assert {p1.reference_number, p2.reference_number} == {"PL-CASE-1", "pl-case-1"}


def test_payment_idempotency_key_unique_per_customer(db_session: Session) -> None:
    customer1 = _create_user(db_session)
    customer2 = _create_user(db_session)
    service = _create_service(db_session)

    # Same idempotency_key is allowed for different customers (ID-03).
    p1 = _make_payment(
        customer1.user_id,
        service.service_id,
        idempotency_key="shared-idem-key",
    )
    p2 = _make_payment(
        customer2.user_id,
        service.service_id,
        idempotency_key="shared-idem-key",
    )
    db_session.add_all([p1, p2])
    db_session.commit()

    # Reusing the same idempotency_key by the same customer must fail.
    db_session.add(
        _make_payment(
            customer1.user_id,
            service.service_id,
            idempotency_key="shared-idem-key",
        )
    )
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_payment_idempotency_key_is_case_sensitive_for_same_customer(
    db_session: Session,
) -> None:
    """Verify (customer_id, idempotency_key) uniqueness is case-sensitive per ID-08."""
    customer = _create_user(db_session)
    service = _create_service(db_session)

    p1 = _make_payment(customer.user_id, service.service_id, idempotency_key="IDEM-KEY-1")
    p2 = _make_payment(customer.user_id, service.service_id, idempotency_key="idem-key-1")
    db_session.add_all([p1, p2])
    db_session.commit()

    assert p1.payment_id != p2.payment_id
    assert {p1.idempotency_key, p2.idempotency_key} == {"IDEM-KEY-1", "idem-key-1"}


@pytest.mark.parametrize(
    "fk_field",
    ["customer_id", "agent_id", "service_id"],
)
def test_payment_enforces_foreign_keys(db_session: Session, fk_field: str) -> None:
    customer = _create_user(db_session)
    service = _create_service(db_session)
    token = uuid.uuid4().hex[:10]
    kwargs: dict[str, object] = {
        "reference_number": f"PL-{token}",
        "idempotency_key": f"idem-{token}",
        "customer_id": customer.user_id,
        "service_id": service.service_id,
        "account_identifier": "MTR-12345678",
        "bill_amount": Decimal("100.00"),
        "service_fee": Decimal("2.50"),
        "total_amount": Decimal("102.50"),
    }
    kwargs[fk_field] = uuid.uuid4()
    db_session.add(Payment(**kwargs))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_payment_customer_only_and_agent_assisted_relationships(
    db_session: Session,
) -> None:
    customer = _create_user(db_session, role=UserRole.CUSTOMER)
    agent = _create_user(db_session, role=UserRole.AGENT)
    service = _create_service(db_session)

    customer_payment = _make_payment(customer.user_id, service.service_id)
    agent_payment = _make_payment(
        customer.user_id,
        service.service_id,
        agent_id=agent.user_id,
    )
    db_session.add_all([customer_payment, agent_payment])
    db_session.commit()

    db_session.expire_all()
    loaded_customer_payment = db_session.get(Payment, customer_payment.payment_id)
    loaded_agent_payment = db_session.get(Payment, agent_payment.payment_id)

    assert loaded_customer_payment is not None
    assert loaded_customer_payment.customer.user_id == customer.user_id
    assert loaded_customer_payment.agent is None
    assert loaded_customer_payment.service.service_id == service.service_id

    assert loaded_agent_payment is not None
    assert loaded_agent_payment.customer.user_id == customer.user_id
    assert loaded_agent_payment.agent is not None
    assert loaded_agent_payment.agent.user_id == agent.user_id
    assert loaded_agent_payment.service.service_id == service.service_id


def test_payment_preserves_decimal_precision(db_session: Session) -> None:
    customer = _create_user(db_session)
    service = _create_service(db_session)
    payment = _make_payment(
        customer.user_id,
        service.service_id,
        bill_amount=Decimal("123.45"),
        service_fee=Decimal("1.85"),
        total_amount=Decimal("125.30"),
    )
    db_session.add(payment)
    db_session.commit()

    db_session.expire_all()
    loaded = db_session.get(Payment, payment.payment_id)
    assert loaded is not None
    assert isinstance(loaded.bill_amount, Decimal)
    assert isinstance(loaded.service_fee, Decimal)
    assert isinstance(loaded.total_amount, Decimal)
    assert loaded.bill_amount == Decimal("123.45")
    assert loaded.service_fee == Decimal("1.85")
    assert loaded.total_amount == Decimal("125.30")
    assert loaded.total_amount == loaded.bill_amount + loaded.service_fee


def test_payment_allows_zero_service_fee_for_promotions(db_session: Session) -> None:
    customer = _create_user(db_session)
    service = _create_service(db_session)
    payment = _make_payment(
        customer.user_id,
        service.service_id,
        bill_amount=Decimal("200.00"),
        service_fee=Decimal("0.00"),
        total_amount=Decimal("200.00"),
    )
    db_session.add(payment)
    db_session.commit()

    db_session.expire_all()
    loaded = db_session.get(Payment, payment.payment_id)
    assert loaded is not None
    assert loaded.service_fee == Decimal("0.00")
    assert loaded.total_amount == Decimal("200.00")


@pytest.mark.parametrize(
    "bill_amount,service_fee,total_amount",
    [
        (Decimal("0.00"), Decimal("0.00"), Decimal("0.00")),
        (Decimal("-10.00"), Decimal("2.50"), Decimal("-7.50")),
        (Decimal("100.00"), Decimal("-0.01"), Decimal("99.99")),
        (Decimal("100.00"), Decimal("2.50"), Decimal("102.00")),
        (Decimal("100.00"), Decimal("2.50"), Decimal("103.00")),
    ],
)
def test_payment_rejects_invalid_amounts(
    db_session: Session,
    bill_amount: Decimal,
    service_fee: Decimal,
    total_amount: Decimal,
) -> None:
    customer = _create_user(db_session)
    service = _create_service(db_session)
    db_session.add(
        _make_payment(
            customer.user_id,
            service.service_id,
            bill_amount=bill_amount,
            service_fee=service_fee,
            total_amount=total_amount,
        )
    )
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_payment_rejects_negative_retry_count(db_session: Session) -> None:
    customer = _create_user(db_session)
    service = _create_service(db_session)
    db_session.add(
        _make_payment(customer.user_id, service.service_id, retry_count=-1)
    )
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


@pytest.mark.parametrize(
    "missing_field",
    [
        "reference_number",
        "idempotency_key",
        "customer_id",
        "service_id",
        "account_identifier",
        "bill_amount",
        "service_fee",
        "total_amount",
    ],
)
def test_payment_requires_non_nullable_fields(
    db_session: Session, missing_field: str
) -> None:
    customer = _create_user(db_session)
    service = _create_service(db_session)
    token = uuid.uuid4().hex[:10]
    kwargs: dict[str, object] = {
        "reference_number": f"PL-{token}",
        "idempotency_key": f"idem-{token}",
        "customer_id": customer.user_id,
        "service_id": service.service_id,
        "account_identifier": "MTR-12345678",
        "bill_amount": Decimal("100.00"),
        "service_fee": Decimal("2.50"),
        "total_amount": Decimal("102.50"),
    }
    kwargs.pop(missing_field)
    db_session.add(Payment(**kwargs))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_payment_created_at_and_updated_at_behavior(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SQLite unit test: deterministically verifies UTC defaults and ORM onupdate.

    Patches datetime inside app.modules.payments.models so _utc_now() returns
    deterministic timestamps without sleeping or relying on wall-clock timing.
    Note: PostgreSQL TIMESTAMPTZ round-trip preservation still requires live
    PostgreSQL verification.
    """
    from app.modules.payments import models as payment_models

    t_created = datetime(2026, 12, 19, 10, 0, 0, tzinfo=timezone.utc)
    t_updated = datetime(2026, 12, 19, 10, 5, 0, tzinfo=timezone.utc)
    current_time = t_created

    class _FakeDateTime:
        @staticmethod
        def now(tz: timezone | None = None) -> datetime:
            return current_time if tz is None else current_time.astimezone(tz)

    monkeypatch.setattr(payment_models, "datetime", _FakeDateTime)

    customer = _create_user(db_session)
    service = _create_service(db_session)
    payment = _make_payment(customer.user_id, service.service_id)
    db_session.add(payment)
    db_session.commit()

    assert payment.created_at == t_created
    assert payment.updated_at == t_created

    current_time = t_updated
    payment.current_state = PaymentState.FUNDS_HELD
    db_session.commit()

    db_session.expire_all()
    loaded = db_session.get(Payment, payment.payment_id)
    assert loaded is not None
    assert loaded.created_at.replace(tzinfo=None) == t_created.replace(tzinfo=None)
    assert loaded.updated_at.replace(tzinfo=None) == t_updated.replace(tzinfo=None)
    assert loaded.updated_at > loaded.created_at
