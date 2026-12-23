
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


def test_registry_accepts_a_new_biller_adapter_without_changing_payment_service():
    from decimal import Decimal

    from app.integrations.biller_adapter import BillerAdapterRegistry

    class NewBillerAdapter:
        def __init__(self):
            self.pay_calls = []

        def pay(
            self, *, biller_code, account_identifier, amount, reference,
            timeout_seconds=10.0,
        ):
            self.pay_calls.append(
                (biller_code, account_identifier, amount, reference)
            )
            return PaymentState.COMPLETED.value

        def query_status(
            self, *, biller_code, reference, timeout_seconds=10.0,
        ):
            return PaymentState.COMPLETED.value

    new_adapter = NewBillerAdapter()
    registry = BillerAdapterRegistry(
        adapters={"NEWBILLER": new_adapter},
    )

    result = registry.pay(
        biller_code="newbiller",
        account_identifier="ACCOUNT-123",
        amount=Decimal("75.00"),
        reference="PL-NEW-001",
    )

    assert result == PaymentState.COMPLETED.value
    assert new_adapter.pay_calls == [
        ("newbiller", "ACCOUNT-123", Decimal("75.00"), "PL-NEW-001")
    ]
    assert registry.query_status(
        biller_code="NEWBILLER",
        reference="PL-NEW-001",
    ) == PaymentState.COMPLETED.value
