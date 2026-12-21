
from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

import app.main  # noqa: F401 - register all project models

from app.core.base import Base
from app.integrations.biller_adapter import (
    MockBillerAdapter,
    build_biller_adapter_from_env,
)
from app.modules.billers.models import (
    Biller,
    BillerService,
    ProtocolType,
    ServiceCategory,
)
from app.modules.payments.exceptions import PaymentValidationError
from app.modules.payments.models import Payment, PaymentState
from app.modules.payments.services import (
    PaymentService,
    UnknownBillerAdapter,
)
from app.modules.users.models import (
    AccountStatus,
    User,
    UserRole,
    VerificationLevel,
)
from app.modules.wallets.services import LedgerService, WalletService


def test_safe_adapter_is_unknown_by_default():
    adapter = build_biller_adapter_from_env({})

    assert isinstance(adapter, UnknownBillerAdapter)

    assert adapter.pay(
        biller_code="TEST",
        account_identifier="acct-1",
        amount=Decimal("10.00"),
        reference="PL-TEST",
    ) == PaymentState.UNKNOWN.value


def test_safe_adapter_status_query_returns_unknown():
    adapter = build_biller_adapter_from_env({})

    assert adapter.query_status(
        biller_code="TEST",
        reference="PL-TEST",
        timeout_seconds=10.0,
    ) == PaymentState.UNKNOWN.value


@pytest.mark.parametrize(
    "result",
    [
        PaymentState.COMPLETED.value,
        PaymentState.FAILED.value,
        PaymentState.UNKNOWN.value,
    ],
)
def test_explicit_mock_adapter_returns_configured_result(result):
    adapter = build_biller_adapter_from_env(
        {
            "PAYLINK_BILLER_ADAPTER_MODE": "mock",
            "PAYLINK_MOCK_BILLER_RESULT": result,
        }
    )

    assert isinstance(adapter, MockBillerAdapter)

    assert adapter.pay(
        biller_code="TEST",
        account_identifier="acct-1",
        amount=Decimal("10.00"),
        reference="PL-TEST",
    ) == result


@pytest.mark.parametrize(
    "result",
    [
        PaymentState.COMPLETED.value,
        PaymentState.FAILED.value,
        PaymentState.UNKNOWN.value,
    ],
)
def test_mock_adapter_can_query_configured_payment_status(result):
    adapter = MockBillerAdapter(result)

    assert adapter.query_status(
        biller_code="TEST",
        reference="PL-TEST",
        timeout_seconds=10.0,
    ) == result


def test_mock_mode_requires_an_explicit_valid_result():
    with pytest.raises(ValueError):
        build_biller_adapter_from_env(
            {"PAYLINK_BILLER_ADAPTER_MODE": "mock"}
        )

    with pytest.raises(ValueError):
        MockBillerAdapter("Maybe")


def test_unknown_adapter_mode_rejects_unknown_configuration_value():
    with pytest.raises(ValueError):
        build_biller_adapter_from_env(
            {"PAYLINK_BILLER_ADAPTER_MODE": "live"}
        )


def test_payment_rejects_inactive_parent_biller_even_when_service_is_active():
    engine = create_engine(
        "sqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )

    Base.metadata.create_all(engine)

    try:
        with Session(engine) as session:
            customer = User(
                full_name="Inactive Biller Test",
                email=f"{uuid4()}@example.test",
                phone_number=f"010{uuid4().int % 10**8:08d}",
                password_hash="test-hash",
                role=UserRole.CUSTOMER.value,
                verification_level=VerificationLevel.BASIC.value,
                account_status=AccountStatus.ACTIVE.value,
            )

            biller = Biller(
                name="Inactive Test Biller",
                code=f"INACTIVE_{uuid4().hex[:8].upper()}",
                protocol_type=ProtocolType.REST_JSON.value,
                is_active=False,
            )

            session.add_all([customer, biller])
            session.flush()

            service_row = BillerService(
                biller_id=biller.biller_id,
                service_name="Still Active Service",
                category=ServiceCategory.MOBILE.value,
                required_input_fields={
                    "account_identifier": "phone"
                },
                min_amount=Decimal("5.00"),
                max_amount=Decimal("10000.00"),
                supports_live_inquiry=False,
                is_active=True,
            )

            session.add(service_row)
            session.flush()

            data = SimpleNamespace(
                service_id=service_row.service_id,
                account_identifier="01000000092",
                bill_amount=Decimal("100.00"),
                idempotency_key=f"inactive-biller-{uuid4()}",
                agent_id=None,
            )

            with pytest.raises(
                PaymentValidationError,
                match="Biller not found or inactive",
            ):
                PaymentService(
                    session,
                    adapter=MockBillerAdapter(
                        PaymentState.COMPLETED.value
                    ),
                ).create_payment(
                    customer_id=customer.user_id,
                    data=data,
                )

            assert session.scalar(
                select(Payment.payment_id)
            ) is None

    finally:
        Base.metadata.drop_all(engine)
        engine.dispose()
