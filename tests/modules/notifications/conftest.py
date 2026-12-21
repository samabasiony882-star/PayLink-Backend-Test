"""Fixtures for the Notifications tests.

ASSUMPTIONS (not verifiable from the supplied files - adapt if your project
already has equivalents):
  * synchronous SQLAlchemy ``Session`` and SQLite in-memory is acceptable for
    ``Base.metadata.create_all`` over all registered models;
  * ``make_user`` fills required User columns generically. If ``User`` has CHECK
    constraints (e.g. on role) pass valid overrides or swap in your user factory.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from decimal import Decimal

import pytest
import sqlalchemy as sa
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.core.base import Base
from app.modules.notifications.models import NotificationChannel
from app.modules.notifications.providers import (
    MockNotificationProvider,
    NotificationProviderRegistry,
)
from app.modules.notifications.services import NotificationService
from app.modules.payments.models import Payment
from app.modules.users.models import User


def _dummy_value(column: sa.Column):
    type_ = column.type
    if isinstance(type_, sa.Uuid):
        return uuid.uuid4()
    if isinstance(type_, sa.Boolean):
        return True
    if isinstance(type_, sa.Integer):
        return 1
    if isinstance(type_, sa.Numeric):
        return Decimal("1.00")
    if isinstance(type_, sa.DateTime):
        return datetime.now(timezone.utc)
    if isinstance(type_, sa.Enum):
        return type_.enums[0]
    if isinstance(type_, sa.JSON):
        return {}
    if isinstance(type_, (sa.String, sa.Text)):
        length = getattr(type_, "length", None) or 60
        return (uuid.uuid4().hex + column.name)[:length]
    raise TypeError(f"Cannot generate a dummy value for {column.name}: {type_!r}")


def make_user(session: Session, **overrides) -> User:
    values = dict(overrides)
    for column in User.__table__.columns:
        if column.key in values or column.nullable:
            continue
        if column.default is not None or column.server_default is not None:
            continue
        values[column.key] = _dummy_value(column)
    user = User(**values)
    session.add(user)
    session.flush()
    return user


def make_payment(session: Session, customer: User, **overrides) -> Payment:
    values = dict(
        reference_number=uuid.uuid4().hex,
        idempotency_key=uuid.uuid4().hex,
        customer_id=customer.user_id,
        service_id=uuid.uuid4(),  # SQLite does not enforce the FK
        account_identifier="acct-1",
        bill_amount=Decimal("100.00"),
        service_fee=Decimal("2.50"),
        total_amount=Decimal("102.50"),
    )
    values.update(overrides)
    payment = Payment(**values)
    session.add(payment)
    session.flush()
    return payment


@pytest.fixture
def engine():
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    yield engine
    engine.dispose()


@pytest.fixture
def session(engine):
    with Session(engine) as session:
        yield session


@pytest.fixture
def user(session) -> User:
    return make_user(session, role="Customer")


@pytest.fixture
def other_user(session) -> User:
    return make_user(session, role="Customer")


@pytest.fixture
def payment(session, user) -> Payment:
    return make_payment(session, user)


@pytest.fixture
def mocks() -> dict[NotificationChannel, MockNotificationProvider]:
    """One mock provider per channel (all succeed by default)."""
    return {channel: MockNotificationProvider(channel) for channel in NotificationChannel}


@pytest.fixture
def make_service(session, mocks):
    def factory(**kwargs) -> NotificationService:
        registry = NotificationProviderRegistry(mocks.values())
        return NotificationService(session, registry, **kwargs)

    return factory


@pytest.fixture
def service(make_service) -> NotificationService:
    return make_service()


@pytest.fixture
def create(service, user, payment):
    def _create(channel=NotificationChannel.SMS, **overrides):
        kwargs = dict(
            user_id=user.user_id,
            payment_id=payment.payment_id,
            channel=channel,
            template_code="PAYMENT_COMPLETED",
            payload={"amount": "102.50"},
        )
        kwargs.update(overrides)
        return service.create_notification(**kwargs)

    return _create
