import uuid
from collections.abc import Generator
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from sqlalchemy import (
    CheckConstraint,
    ForeignKeyConstraint,
    String,
    Text,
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
from app.modules.payments.models import Payment, PaymentState, PaymentStateHistory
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
            PaymentStateHistory.__table__,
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


def _create_payment(session: Session) -> Payment:
    token = uuid.uuid4().hex[:8]
    user = User(
        full_name=f"User {token}",
        email=f"user-{token}@example.com",
        phone_number=f"+2010{uuid.uuid4().int % 100_000_000:08d}",
        password_hash="$argon2id$v=19$example-hash",
        role=UserRole.CUSTOMER,
    )
    biller = Biller(
        name=f"ElectroCo {token}",
        code=f"ELEC_{token}",
        protocol_type=ProtocolType.REST_JSON,
    )
    session.add_all([user, biller])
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
        customer_id=user.user_id,
        service_id=service.service_id,
        account_identifier="MTR-12345678",
        bill_amount=Decimal("100.00"),
        service_fee=Decimal("2.50"),
        total_amount=Decimal("102.50"),
    )
    session.add(payment)
    session.flush()
    return payment


def _make_history(payment_id: uuid.UUID, **overrides: object) -> PaymentStateHistory:
    data: dict[str, object] = {
        "payment_id": payment_id,
        "from_state": PaymentState.INITIATED,
        "to_state": PaymentState.FUNDS_HELD,
        "trigger_event": "funds_held",
    }
    data.update(overrides)
    return PaymentStateHistory(**data)


def test_payment_state_history_registered_in_base_metadata_with_expected_schema() -> None:
    assert "payment_state_history" in Base.metadata.tables

    table = Base.metadata.tables["payment_state_history"]
    assert set(table.columns.keys()) == {
        "history_id",
        "payment_id",
        "from_state",
        "to_state",
        "trigger_event",
        "reason",
        "transitioned_at",
    }
    assert len(table.columns) == 7
    assert [col.name for col in table.primary_key.columns] == ["history_id"]

    assert table.c.history_id.nullable is False
    assert table.c.payment_id.nullable is False
    assert table.c.from_state.nullable is True
    assert table.c.to_state.nullable is False
    assert table.c.trigger_event.nullable is False
    assert table.c.reason.nullable is True
    assert table.c.transitioned_at.nullable is False

    assert isinstance(table.c.from_state.type, String)
    assert table.c.from_state.type.length == 20
    assert isinstance(table.c.to_state.type, String)
    assert table.c.to_state.type.length == 20
    assert isinstance(table.c.trigger_event.type, String)
    assert table.c.trigger_event.type.length == 100
    assert isinstance(table.c.reason.type, Text)

    fk_names = {
        c.name for c in table.constraints if isinstance(c, ForeignKeyConstraint)
    }
    assert "fk_payment_state_history_payment_id_payments" in fk_names

    check_names = {
        c.name for c in table.constraints if isinstance(c, CheckConstraint)
    }
    assert {
        "ck_payment_state_history_from_state",
        "ck_payment_state_history_to_state",
    } <= check_names

    indexes = {idx.name: idx for idx in table.indexes}
    assert "ix_payment_state_history_payment_id_transitioned_at" in indexes
    lookup_index = indexes["ix_payment_state_history_payment_id_transitioned_at"]
    assert lookup_index.unique is False
    assert [col.name for col in lookup_index.columns] == [
        "payment_id",
        "transitioned_at",
    ]


def test_payment_state_history_lookup_index_postgresql_ddl_compilation() -> None:
    lookup_index = next(
        idx
        for idx in PaymentStateHistory.__table__.indexes
        if idx.name == "ix_payment_state_history_payment_id_transitioned_at"
    )
    index_ddl = str(CreateIndex(lookup_index).compile(dialect=postgresql.dialect()))
    assert (
        index_ddl
        == "CREATE INDEX ix_payment_state_history_payment_id_transitioned_at "
        "ON payment_state_history (payment_id, transitioned_at)"
    )


def test_payment_state_history_postgresql_ddl_compilation() -> None:
    ddl = str(
        CreateTable(PaymentStateHistory.__table__).compile(dialect=postgresql.dialect())
    )
    assert "history_id UUID NOT NULL" in ddl
    assert "payment_id UUID NOT NULL" in ddl
    assert "from_state VARCHAR(20)" in ddl
    assert "from_state VARCHAR(20) NOT NULL" not in ddl
    assert "to_state VARCHAR(20) NOT NULL" in ddl
    assert "trigger_event VARCHAR(100) NOT NULL" in ddl
    assert "reason TEXT" in ddl
    assert "reason TEXT NOT NULL" not in ddl
    assert "transitioned_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL" in ddl
    assert "CONSTRAINT pk_payment_state_history PRIMARY KEY (history_id)" in ddl
    assert (
        "CONSTRAINT fk_payment_state_history_payment_id_payments "
        "FOREIGN KEY(payment_id) REFERENCES payments (payment_id)" in ddl
    )
    assert (
        "CONSTRAINT ck_payment_state_history_from_state CHECK "
        "(from_state IS NULL OR from_state IN ('Initiated', 'FundsHeld', 'Rejected', "
        "'SentToBiller', 'Completed', 'Failed', 'Unknown', 'Refunded'))" in ddl
    )
    assert (
        "CONSTRAINT ck_payment_state_history_to_state CHECK "
        "(to_state IN ('Initiated', 'FundsHeld', 'Rejected', "
        "'SentToBiller', 'Completed', 'Failed', 'Unknown', 'Refunded'))" in ddl
    )


def test_payment_state_history_uuid_generation_and_initial_transition(
    db_session: Session,
) -> None:
    """SQLite unit test: checks UUID v4 generation, nullable from_state/reason, and relationship."""
    payment = _create_payment(db_session)
    h1 = _make_history(
        payment.payment_id,
        from_state=None,
        to_state=PaymentState.INITIATED,
        trigger_event="payment_initiated",
        reason=None,
    )
    h2 = _make_history(
        payment.payment_id,
        from_state=PaymentState.INITIATED,
        to_state=PaymentState.REJECTED,
        trigger_event="limit_exceeded",
        reason="Daily limit exceeded",
    )
    db_session.add_all([h1, h2])
    db_session.commit()

    assert isinstance(h1.history_id, uuid.UUID)
    assert h1.history_id.version == 4
    assert isinstance(h2.history_id, uuid.UUID)
    assert h2.history_id.version == 4
    assert h1.history_id != h2.history_id

    db_session.expire_all()
    loaded1 = db_session.get(PaymentStateHistory, h1.history_id)
    loaded2 = db_session.get(PaymentStateHistory, h2.history_id)
    assert loaded1 is not None
    assert loaded1.from_state is None
    assert loaded1.to_state == PaymentState.INITIATED
    assert loaded1.reason is None
    assert loaded1.payment.payment_id == payment.payment_id
    assert loaded1.transitioned_at is not None

    assert loaded2 is not None
    assert loaded2.from_state == PaymentState.INITIATED
    assert loaded2.to_state == PaymentState.REJECTED
    assert loaded2.reason == "Daily limit exceeded"


def test_payment_state_history_transitioned_at_utc_default(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SQLite unit test: verifies UTC default deterministically.

    Note: PostgreSQL TIMESTAMPTZ round-trip preservation still requires live
    PostgreSQL verification.
    """
    from app.modules.payments import models as payment_models

    fixed_utc = datetime(2026, 12, 20, 1, 30, 0, tzinfo=timezone.utc)

    class _FakeDateTime:
        @staticmethod
        def now(tz: timezone | None = None) -> datetime:
            return fixed_utc if tz is None else fixed_utc.astimezone(tz)

    monkeypatch.setattr(payment_models, "datetime", _FakeDateTime)

    payment = _create_payment(db_session)
    history = _make_history(payment.payment_id)
    db_session.add(history)
    db_session.commit()

    assert history.transitioned_at == fixed_utc
    assert history.transitioned_at.tzinfo is timezone.utc


def test_payment_state_history_enforces_payment_fk(db_session: Session) -> None:
    db_session.add(_make_history(uuid.uuid4()))
    with pytest.raises(IntegrityError, match="FOREIGN KEY constraint failed"):
        db_session.commit()
    db_session.rollback()


@pytest.mark.parametrize("missing_field", ["payment_id", "to_state", "trigger_event"])
def test_payment_state_history_requires_non_nullable_fields(
    db_session: Session, missing_field: str
) -> None:
    payment = _create_payment(db_session)
    kwargs: dict[str, object] = {
        "payment_id": payment.payment_id,
        "from_state": PaymentState.INITIATED,
        "to_state": PaymentState.FUNDS_HELD,
        "trigger_event": "funds_held",
    }
    kwargs.pop(missing_field)
    db_session.add(PaymentStateHistory(**kwargs))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


@pytest.mark.parametrize("state", list(PaymentState))
def test_payment_state_history_accepts_all_valid_states(
    db_session: Session, state: PaymentState
) -> None:
    payment = _create_payment(db_session)
    history = _make_history(
        payment.payment_id,
        from_state=state,
        to_state=state,
    )
    db_session.add(history)
    db_session.commit()
    assert history.from_state == state.value
    assert history.to_state == state.value


@pytest.mark.parametrize("state_field", ["from_state", "to_state"])
def test_payment_state_history_rejects_invalid_states(
    db_session: Session, state_field: str
) -> None:
    payment = _create_payment(db_session)
    db_session.add(_make_history(payment.payment_id, **{state_field: "Cancelled"}))
    with pytest.raises(IntegrityError, match="CHECK constraint failed"):
        db_session.commit()
    db_session.rollback()
