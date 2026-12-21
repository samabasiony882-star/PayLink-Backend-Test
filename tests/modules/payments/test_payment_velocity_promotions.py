from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

import app.main
from app.core.base import Base
from app.integrations.biller_adapter import MockBillerAdapter
from app.modules.billers.models import Biller, BillerService, ProtocolType, ServiceCategory
from app.modules.payments.exceptions import VelocityLimitExceededError
from app.modules.payments.models import Payment, PaymentState
from app.modules.payments.services import PaymentService
from app.modules.system_configs.models import ConfigDataType, SystemConfig
from app.modules.users.models import AccountStatus, User, UserRole, VerificationLevel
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


def make_world(db):
    token = uuid4().hex
    customer = User(
        full_name="Velocity Test Customer",
        email=f"{token}@example.test",
        phone_number=f"01{uuid4().int % 10**9:09d}",
        password_hash="test-hash",
        role=UserRole.CUSTOMER.value,
        verification_level=VerificationLevel.BASIC.value,
        account_status=AccountStatus.ACTIVE.value,
    )

    biller = Biller(
        name="Rules Test Biller",
        code=f"RULES_{token[:10].upper()}",
        protocol_type=ProtocolType.REST_JSON.value,
        is_active=True,
    )

    db.add_all([customer, biller])
    db.flush()

    service = BillerService(
        biller_id=biller.biller_id,
        service_name="Mobile Recharge",
        category=ServiceCategory.MOBILE.value,
        required_input_fields={"account_identifier": "phone"},
        min_amount=Decimal("5.00"),
        max_amount=Decimal("10000.00"),
        supports_live_inquiry=False,
        is_active=True,
    )
    db.add(service)
    db.flush()

    wallet = WalletService(db).create_wallet(customer.user_id)
    LedgerService(db).top_up(wallet.wallet_id, Decimal("1000.00"))

    data = SimpleNamespace(
        service_id=service.service_id,
        account_identifier="01000000002",
        bill_amount=Decimal("5.00"),
        idempotency_key=f"rules-{uuid4()}",
        agent_id=None,
    )

    return customer, biller, service, wallet, data


def test_sixth_payment_attempt_blocks_customer_for_ten_minutes(session):
    customer, _, _, _, data = make_world(session)

    fixed_now = [datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)]

    service = PaymentService(
        session,
        adapter=MockBillerAdapter(PaymentState.COMPLETED.value),
        clock=lambda: fixed_now[0],
    )

    for index in range(5):
        data.idempotency_key = f"velocity-{index}"

        payment = service.create_payment(
            customer_id=customer.user_id,
            data=data,
        )

        assert payment.current_state == PaymentState.COMPLETED.value

    data.idempotency_key = "velocity-sixth"

    with pytest.raises(VelocityLimitExceededError):
        service.create_payment(
            customer_id=customer.user_id,
            data=data,
        )

    assert customer.account_status == AccountStatus.BLOCKED.value

    expected_expiry = fixed_now[0] + timedelta(minutes=10)
    assert customer.blocked_until.replace(tzinfo=timezone.utc) == expected_expiry

    assert (
        session.query(Payment)
        .filter_by(customer_id=customer.user_id)
        .count()
        == 5
    )

    # Save the block, just as the API router does before returning HTTP 429.
    session.commit()

    fixed_now[0] += timedelta(minutes=10)
    data.idempotency_key = "velocity-after-expiry"

    payment = service.create_payment(
        customer_id=customer.user_id,
        data=data,
    )

    assert payment.current_state == PaymentState.COMPLETED.value
    assert customer.account_status == AccountStatus.ACTIVE.value
    assert customer.blocked_until is None


@pytest.mark.parametrize(
    ("start_date", "end_date", "expected_fee"),
    [
        ("2026-12-21", "2026-12-21", Decimal("0.00")),
        ("2026-12-22", "2026-12-23", Decimal("1.00")),
    ],
)
def test_promotion_waives_fee_only_inside_inclusive_date_window(
    session, start_date, end_date, expected_fee
):
    customer, biller, _, _, data = make_world(session)

    token = uuid4().hex
    admin = User(
        full_name="Rules Test Admin",
        email=f"admin-{token}@example.test",
        phone_number=f"01{uuid4().int % 10**9:09d}",
        password_hash="test-hash",
        role=UserRole.ADMIN.value,
        account_status=AccountStatus.ACTIVE.value,
    )
    session.add(admin)
    session.flush()

    prefix = f"promo.{biller.code.lower()}"

    session.add_all([
        SystemConfig(
            config_key=f"{prefix}.start_date",
            config_value=start_date,
            data_type=ConfigDataType.DATE.value,
            updated_by_admin_id=admin.user_id,
        ),
        SystemConfig(
            config_key=f"{prefix}.end_date",
            config_value=end_date,
            data_type=ConfigDataType.DATE.value,
            updated_by_admin_id=admin.user_id,
        ),
    ])
    session.flush()

    fixed_now = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)

    payment_service = PaymentService(
        session,
        adapter=MockBillerAdapter(PaymentState.COMPLETED.value),
        clock=lambda: fixed_now,
    )

    payment = payment_service.create_payment(
        customer_id=customer.user_id,
        data=data,
    )

    assert payment.service_fee == expected_fee
    assert payment.total_amount == payment.bill_amount + expected_fee
