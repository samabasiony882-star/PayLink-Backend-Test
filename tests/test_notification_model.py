import uuid
from collections.abc import Generator
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from sqlalchemy import (
    CheckConstraint,
    ForeignKeyConstraint,
    Integer,
    String,
    Text,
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
from app.modules.notifications.models import (
    Notification,
    NotificationChannel,
    NotificationStatus,
)
from app.modules.payments.models import Payment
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
            Notification.__table__,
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


def _create_user_and_payment(session: Session) -> tuple[User, Payment]:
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
    return user, payment


def _make_notification(
    user_id: uuid.UUID,
    payment_id: uuid.UUID,
    **overrides: object,
) -> Notification:
    data: dict[str, object] = {
        "user_id": user_id,
        "payment_id": payment_id,
        "channel": NotificationChannel.SMS,
        "template_code": "PAYMENT_COMPLETED",
        "payload": '{"reference_number": "PL-123", "amount": "102.50"}',
    }
    data.update(overrides)
    return Notification(**data)


def test_notification_registered_in_base_metadata_with_expected_schema() -> None:
    assert "notifications" in Base.metadata.tables

    table = Base.metadata.tables["notifications"]
    assert set(table.columns.keys()) == {
        "notification_id",
        "user_id",
        "payment_id",
        "channel",
        "template_code",
        "payload",
        "status",
        "retry_count",
        "created_at",
        "last_attempt_at",
    }
    assert len(table.columns) == 10
    assert [col.name for col in table.primary_key.columns] == ["notification_id"]

    assert table.c.last_attempt_at.nullable is True
    for col_name in (
        "notification_id",
        "user_id",
        "payment_id",
        "channel",
        "template_code",
        "payload",
        "status",
        "retry_count",
        "created_at",
    ):
        assert table.c[col_name].nullable is False

    assert isinstance(table.c.channel.type, String)
    assert table.c.channel.type.length == 20
    assert isinstance(table.c.template_code.type, String)
    assert table.c.template_code.type.length == 100
    assert isinstance(table.c.payload.type, Text)
    assert isinstance(table.c.status.type, String)
    assert table.c.status.type.length == 20
    assert isinstance(table.c.retry_count.type, Integer)

    fk_names = {
        c.name for c in table.constraints if isinstance(c, ForeignKeyConstraint)
    }
    assert {
        "fk_notifications_user_id_users",
        "fk_notifications_payment_id_payments",
    } <= fk_names

    check_names = {
        c.name for c in table.constraints if isinstance(c, CheckConstraint)
    }
    assert {
        "ck_notifications_channel",
        "ck_notifications_status",
        "ck_notifications_retry_count",
    } <= check_names


def test_notification_postgresql_ddl_compilation() -> None:
    ddl = str(CreateTable(Notification.__table__).compile(dialect=postgresql.dialect()))
    assert "notification_id UUID NOT NULL" in ddl
    assert "user_id UUID NOT NULL" in ddl
    assert "payment_id UUID NOT NULL" in ddl
    assert "channel VARCHAR(20) NOT NULL" in ddl
    assert "template_code VARCHAR(100) NOT NULL" in ddl
    assert "payload TEXT NOT NULL" in ddl
    assert "status VARCHAR(20) DEFAULT 'Pending' NOT NULL" in ddl
    assert "retry_count INTEGER DEFAULT '0' NOT NULL" in ddl
    assert "created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL" in ddl
    assert "last_attempt_at TIMESTAMP WITH TIME ZONE" in ddl
    assert "last_attempt_at TIMESTAMP WITH TIME ZONE NOT NULL" not in ddl
    assert "CONSTRAINT pk_notifications PRIMARY KEY (notification_id)" in ddl
    assert (
        "CONSTRAINT ck_notifications_channel CHECK "
        "(channel IN ('SMS', 'Email', 'Push'))" in ddl
    )
    assert (
        "CONSTRAINT ck_notifications_status CHECK "
        "(status IN ('Pending', 'Delivered', 'Failed', 'Undelivered'))" in ddl
    )
    assert "CONSTRAINT ck_notifications_retry_count CHECK (retry_count >= 0)" in ddl
    assert (
        "CONSTRAINT fk_notifications_user_id_users "
        "FOREIGN KEY(user_id) REFERENCES users (user_id)" in ddl
    )
    assert (
        "CONSTRAINT fk_notifications_payment_id_payments "
        "FOREIGN KEY(payment_id) REFERENCES payments (payment_id)" in ddl
    )


def test_notification_uuid_generation_defaults_and_relationships(
    db_session: Session,
) -> None:
    """SQLite unit test: checks UUID v4, defaults, nullable last_attempt_at, and relationships."""
    user, payment = _create_user_and_payment(db_session)
    n1 = _make_notification(user.user_id, payment.payment_id)
    n2 = _make_notification(
        user.user_id,
        payment.payment_id,
        channel=NotificationChannel.PUSH,
    )
    db_session.add_all([n1, n2])
    db_session.commit()

    assert isinstance(n1.notification_id, uuid.UUID)
    assert n1.notification_id.version == 4
    assert isinstance(n2.notification_id, uuid.UUID)
    assert n2.notification_id.version == 4
    assert n1.notification_id != n2.notification_id

    db_session.expire_all()
    loaded = db_session.get(Notification, n1.notification_id)
    assert loaded is not None
    assert loaded.status == NotificationStatus.PENDING
    assert loaded.retry_count == 0
    assert loaded.created_at is not None
    assert loaded.last_attempt_at is None
    assert loaded.user.user_id == user.user_id
    assert loaded.payment.payment_id == payment.payment_id


def test_notification_timestamps_utc_default_and_last_attempt(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SQLite unit test: deterministically verifies UTC created_at default.

    Note: PostgreSQL TIMESTAMPTZ round-trip preservation still requires live
    PostgreSQL verification.
    """
    from app.modules.notifications import models as notification_models

    fixed_utc = datetime(2026, 12, 20, 1, 45, 0, tzinfo=timezone.utc)
    attempt_utc = datetime(2026, 12, 20, 1, 46, 0, tzinfo=timezone.utc)

    class _FakeDateTime:
        @staticmethod
        def now(tz: timezone | None = None) -> datetime:
            return fixed_utc if tz is None else fixed_utc.astimezone(tz)

    monkeypatch.setattr(notification_models, "datetime", _FakeDateTime)

    user, payment = _create_user_and_payment(db_session)
    notif = _make_notification(user.user_id, payment.payment_id)
    db_session.add(notif)
    db_session.commit()

    assert notif.created_at == fixed_utc
    assert notif.created_at.tzinfo is timezone.utc
    assert notif.last_attempt_at is None

    notif.last_attempt_at = attempt_utc
    notif.status = NotificationStatus.DELIVERED
    db_session.commit()

    db_session.expire_all()
    loaded = db_session.get(Notification, notif.notification_id)
    assert loaded is not None
    assert loaded.last_attempt_at is not None
    assert loaded.last_attempt_at.replace(tzinfo=None) == attempt_utc.replace(
        tzinfo=None
    )


@pytest.mark.parametrize("channel", list(NotificationChannel))
def test_notification_accepts_allowed_channels(
    db_session: Session, channel: NotificationChannel
) -> None:
    user, payment = _create_user_and_payment(db_session)
    notif = _make_notification(user.user_id, payment.payment_id, channel=channel)
    db_session.add(notif)
    db_session.commit()
    assert notif.channel == channel.value


def test_notification_rejects_disallowed_channel(db_session: Session) -> None:
    user, payment = _create_user_and_payment(db_session)
    db_session.add(
        _make_notification(user.user_id, payment.payment_id, channel="WhatsApp")
    )
    with pytest.raises(IntegrityError, match="CHECK constraint failed"):
        db_session.commit()
    db_session.rollback()


@pytest.mark.parametrize("status", list(NotificationStatus))
def test_notification_accepts_allowed_statuses(
    db_session: Session, status: NotificationStatus
) -> None:
    user, payment = _create_user_and_payment(db_session)
    notif = _make_notification(user.user_id, payment.payment_id, status=status)
    db_session.add(notif)
    db_session.commit()
    assert notif.status == status.value


def test_notification_rejects_disallowed_status(db_session: Session) -> None:
    user, payment = _create_user_and_payment(db_session)
    db_session.add(
        _make_notification(user.user_id, payment.payment_id, status="Sent")
    )
    with pytest.raises(IntegrityError, match="CHECK constraint failed"):
        db_session.commit()
    db_session.rollback()


def test_notification_rejects_negative_retry_count(db_session: Session) -> None:
    user, payment = _create_user_and_payment(db_session)
    db_session.add(
        _make_notification(user.user_id, payment.payment_id, retry_count=-1)
    )
    with pytest.raises(IntegrityError, match="CHECK constraint failed"):
        db_session.commit()
    db_session.rollback()


@pytest.mark.parametrize("fk_field", ["user_id", "payment_id"])
def test_notification_enforces_foreign_keys(
    db_session: Session, fk_field: str
) -> None:
    user, payment = _create_user_and_payment(db_session)
    kwargs: dict[str, object] = {
        "user_id": user.user_id,
        "payment_id": payment.payment_id,
        "channel": NotificationChannel.SMS,
        "template_code": "PAYMENT_COMPLETED",
        "payload": "{}",
    }
    kwargs[fk_field] = uuid.uuid4()
    db_session.add(Notification(**kwargs))
    with pytest.raises(IntegrityError, match="FOREIGN KEY constraint failed"):
        db_session.commit()
    db_session.rollback()


@pytest.mark.parametrize(
    "missing_field",
    ["user_id", "payment_id", "channel", "template_code", "payload"],
)
def test_notification_requires_non_nullable_fields(
    db_session: Session, missing_field: str
) -> None:
    user, payment = _create_user_and_payment(db_session)
    kwargs: dict[str, object] = {
        "user_id": user.user_id,
        "payment_id": payment.payment_id,
        "channel": NotificationChannel.SMS,
        "template_code": "PAYMENT_COMPLETED",
        "payload": "{}",
    }
    kwargs.pop(missing_field)
    db_session.add(Notification(**kwargs))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()
