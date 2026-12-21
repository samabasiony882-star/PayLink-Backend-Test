import uuid
from collections.abc import Generator
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from sqlalchemy import (
    CheckConstraint,
    ForeignKeyConstraint,
    Numeric,
    String,
    Text,
    UniqueConstraint,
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
from app.modules.payments.models import (
    Payment,
    PaymentState,
    RefundRequest,
    RefundStatus,
)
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
            RefundRequest.__table__,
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


def _create_payment(
    session: Session,
    customer_id: uuid.UUID,
    *,
    current_state: PaymentState = PaymentState.COMPLETED,
) -> Payment:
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
        current_state=current_state,
    )
    session.add(payment)
    session.flush()
    return payment


def _make_refund_request(
    payment_id: uuid.UUID,
    requested_by_user_id: uuid.UUID,
    **overrides: object,
) -> RefundRequest:
    data: dict[str, object] = {
        "payment_id": payment_id,
        "requested_by_user_id": requested_by_user_id,
        "refund_amount": Decimal("100.00"),
    }
    data.update(overrides)
    return RefundRequest(**data)


def test_refund_request_registered_in_base_metadata_with_expected_schema() -> None:
    assert "refund_requests" in Base.metadata.tables

    table = Base.metadata.tables["refund_requests"]
    assert set(table.columns.keys()) == {
        "refund_id",
        "payment_id",
        "requested_by_user_id",
        "reviewed_by_support_id",
        "refund_amount",
        "status",
        "reason",
        "created_at",
        "resolved_at",
    }
    assert len(table.columns) == 9
    assert [col.name for col in table.primary_key.columns] == ["refund_id"]

    assert table.c.refund_id.nullable is False
    assert table.c.payment_id.nullable is False
    assert table.c.requested_by_user_id.nullable is False
    assert table.c.reviewed_by_support_id.nullable is True
    assert table.c.refund_amount.nullable is False
    assert table.c.status.nullable is False
    assert table.c.reason.nullable is True
    assert table.c.created_at.nullable is False
    assert table.c.resolved_at.nullable is True

    amount_type = table.c.refund_amount.type
    assert isinstance(amount_type, Numeric)
    assert amount_type.precision == 12
    assert amount_type.scale == 2
    assert amount_type.asdecimal is True

    assert isinstance(table.c.status.type, String)
    assert table.c.status.type.length == 20
    assert isinstance(table.c.reason.type, Text)

    # ERD allows multiple refund requests per payment (no UNIQUE constraint on payment_id).
    unique_constraints = [
        c for c in table.constraints if isinstance(c, UniqueConstraint)
    ]
    assert unique_constraints == []

    fk_names = {
        c.name for c in table.constraints if isinstance(c, ForeignKeyConstraint)
    }
    assert {
        "fk_refund_requests_payment_id_payments",
        "fk_refund_requests_requested_by_user_id_users",
        "fk_refund_requests_reviewed_by_support_id_users",
    } <= fk_names

    check_names = {
        c.name for c in table.constraints if isinstance(c, CheckConstraint)
    }
    assert {
        "ck_refund_requests_refund_amount",
        "ck_refund_requests_status",
    } <= check_names


def test_refund_request_postgresql_ddl_compilation() -> None:
    ddl = str(CreateTable(RefundRequest.__table__).compile(dialect=postgresql.dialect()))
    assert "refund_id UUID NOT NULL" in ddl
    assert "payment_id UUID NOT NULL" in ddl
    assert "requested_by_user_id UUID NOT NULL" in ddl
    assert "reviewed_by_support_id UUID" in ddl
    assert "reviewed_by_support_id UUID NOT NULL" not in ddl
    assert "refund_amount NUMERIC(12, 2) NOT NULL" in ddl
    assert "status VARCHAR(20) DEFAULT 'Pending' NOT NULL" in ddl
    assert "reason TEXT" in ddl
    assert "reason TEXT NOT NULL" not in ddl
    assert "created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL" in ddl
    assert "resolved_at TIMESTAMP WITH TIME ZONE" in ddl
    assert "resolved_at TIMESTAMP WITH TIME ZONE NOT NULL" not in ddl
    assert "CONSTRAINT pk_refund_requests PRIMARY KEY (refund_id)" in ddl
    assert "CONSTRAINT ck_refund_requests_refund_amount CHECK (refund_amount > 0)" in ddl
    assert (
        "CONSTRAINT ck_refund_requests_status CHECK "
        "(status IN ('Pending', 'Approved', 'Rejected'))" in ddl
    )
    assert (
        "CONSTRAINT fk_refund_requests_payment_id_payments "
        "FOREIGN KEY(payment_id) REFERENCES payments (payment_id)" in ddl
    )
    assert (
        "CONSTRAINT fk_refund_requests_requested_by_user_id_users "
        "FOREIGN KEY(requested_by_user_id) REFERENCES users (user_id)" in ddl
    )
    assert (
        "CONSTRAINT fk_refund_requests_reviewed_by_support_id_users "
        "FOREIGN KEY(reviewed_by_support_id) REFERENCES users (user_id)" in ddl
    )


def test_refund_request_uuid_generation_and_defaults(db_session: Session) -> None:
    customer = _create_user(db_session, role=UserRole.CUSTOMER)
    payment = _create_payment(db_session, customer.user_id)

    r1 = _make_refund_request(payment.payment_id, customer.user_id)
    r2 = _make_refund_request(
        payment.payment_id,
        customer.user_id,
        reason="Duplicate payment mistake",
    )
    db_session.add_all([r1, r2])
    db_session.commit()

    assert isinstance(r1.refund_id, uuid.UUID)
    assert r1.refund_id.version == 4
    assert isinstance(r2.refund_id, uuid.UUID)
    assert r2.refund_id.version == 4
    assert r1.refund_id != r2.refund_id

    assert r1.status == RefundStatus.PENDING
    assert r1.reviewed_by_support_id is None
    assert r1.reason is None
    assert r1.resolved_at is None
    assert r1.created_at is not None


def test_refund_request_relationships_and_multiple_per_payment(
    db_session: Session,
) -> None:
    customer = _create_user(db_session, role=UserRole.CUSTOMER)
    support = _create_user(db_session, role=UserRole.SUPPORT)
    payment = _create_payment(db_session, customer.user_id)
    resolved_time = datetime(2026, 12, 20, 2, 0, 0, tzinfo=timezone.utc)

    first = _make_refund_request(
        payment.payment_id,
        customer.user_id,
        reviewed_by_support_id=support.user_id,
        status=RefundStatus.REJECTED,
        reason="Insufficient evidence",
        resolved_at=resolved_time,
    )
    second = _make_refund_request(
        payment.payment_id,
        customer.user_id,
        status=RefundStatus.PENDING,
        reason="Follow-up request",
    )
    db_session.add_all([first, second])
    db_session.commit()

    db_session.expire_all()
    loaded_first = db_session.get(RefundRequest, first.refund_id)
    loaded_second = db_session.get(RefundRequest, second.refund_id)

    assert loaded_first is not None
    assert loaded_first.payment.payment_id == payment.payment_id
    assert loaded_first.requested_by_user.user_id == customer.user_id
    assert loaded_first.reviewed_by_support is not None
    assert loaded_first.reviewed_by_support.user_id == support.user_id
    assert loaded_first.resolved_at is not None
    assert loaded_first.resolved_at.replace(tzinfo=None) == resolved_time.replace(
        tzinfo=None
    )

    assert loaded_second is not None
    assert loaded_second.payment.payment_id == payment.payment_id
    assert loaded_second.requested_by_user.user_id == customer.user_id
    assert loaded_second.reviewed_by_support is None
    assert loaded_second.resolved_at is None


def test_refund_request_preserves_decimal_precision(db_session: Session) -> None:
    customer = _create_user(db_session)
    payment = _create_payment(db_session, customer.user_id)
    req = _make_refund_request(
        payment.payment_id,
        customer.user_id,
        refund_amount=Decimal("45.67"),
    )
    db_session.add(req)
    db_session.commit()

    db_session.expire_all()
    loaded = db_session.get(RefundRequest, req.refund_id)
    assert loaded is not None
    assert isinstance(loaded.refund_amount, Decimal)
    assert loaded.refund_amount == Decimal("45.67")


@pytest.mark.parametrize("invalid_amount", [Decimal("0.00"), Decimal("-10.00")])
def test_refund_request_rejects_non_positive_amount(
    db_session: Session, invalid_amount: Decimal
) -> None:
    customer = _create_user(db_session)
    payment = _create_payment(db_session, customer.user_id)
    db_session.add(
        _make_refund_request(
            payment.payment_id,
            customer.user_id,
            refund_amount=invalid_amount,
        )
    )
    with pytest.raises(IntegrityError, match="CHECK constraint failed"):
        db_session.commit()
    db_session.rollback()


@pytest.mark.parametrize("status", list(RefundStatus))
def test_refund_request_accepts_allowed_statuses(
    db_session: Session, status: RefundStatus
) -> None:
    customer = _create_user(db_session)
    payment = _create_payment(db_session, customer.user_id)
    req = _make_refund_request(
        payment.payment_id,
        customer.user_id,
        status=status,
    )
    db_session.add(req)
    db_session.commit()
    assert req.status == status.value


def test_refund_request_rejects_disallowed_status(db_session: Session) -> None:
    customer = _create_user(db_session)
    payment = _create_payment(db_session, customer.user_id)
    db_session.add(
        _make_refund_request(
            payment.payment_id,
            customer.user_id,
            status="Cancelled",
        )
    )
    with pytest.raises(IntegrityError, match="CHECK constraint failed"):
        db_session.commit()
    db_session.rollback()


@pytest.mark.parametrize(
    "fk_field",
    ["payment_id", "requested_by_user_id", "reviewed_by_support_id"],
)
def test_refund_request_enforces_foreign_keys(
    db_session: Session, fk_field: str
) -> None:
    customer = _create_user(db_session)
    payment = _create_payment(db_session, customer.user_id)
    kwargs: dict[str, object] = {
        "payment_id": payment.payment_id,
        "requested_by_user_id": customer.user_id,
        "refund_amount": Decimal("50.00"),
    }
    kwargs[fk_field] = uuid.uuid4()
    db_session.add(RefundRequest(**kwargs))
    with pytest.raises(IntegrityError, match="FOREIGN KEY constraint failed"):
        db_session.commit()
    db_session.rollback()


@pytest.mark.parametrize(
    "missing_field",
    ["payment_id", "requested_by_user_id", "refund_amount"],
)
def test_refund_request_requires_non_nullable_fields(
    db_session: Session, missing_field: str
) -> None:
    customer = _create_user(db_session)
    payment = _create_payment(db_session, customer.user_id)
    kwargs: dict[str, object] = {
        "payment_id": payment.payment_id,
        "requested_by_user_id": customer.user_id,
        "refund_amount": Decimal("50.00"),
    }
    kwargs.pop(missing_field)
    db_session.add(RefundRequest(**kwargs))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_refund_request_created_at_utc_default(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SQLite unit test: deterministically verifies UTC created_at default.

    Note: PostgreSQL TIMESTAMPTZ round-trip preservation still requires live
    PostgreSQL verification.
    """
    from app.modules.payments import models as payment_models

    fixed_utc = datetime(2026, 12, 20, 1, 40, 0, tzinfo=timezone.utc)

    class _FakeDateTime:
        @staticmethod
        def now(tz: timezone | None = None) -> datetime:
            return fixed_utc if tz is None else fixed_utc.astimezone(tz)

    monkeypatch.setattr(payment_models, "datetime", _FakeDateTime)

    customer = _create_user(db_session)
    payment = _create_payment(db_session, customer.user_id)
    req = _make_refund_request(payment.payment_id, customer.user_id)
    db_session.add(req)
    db_session.commit()

    assert req.created_at == fixed_utc
    assert req.created_at.tzinfo is timezone.utc
    assert req.resolved_at is None
