from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
import app.main  # noqa: F401 - register all project models
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.core.base import Base
from app.integrations.biller_adapter import MockBillerAdapter
from app.modules.billers.models import Biller, BillerService, ProtocolType, ServiceCategory
from app.modules.payments.models import Payment, PaymentState, RefundRequest, RefundStatus
from app.modules.payments.refunds_router import router as refunds_router
from app.modules.payments.refund_services import RefundManagementService
from app.modules.payments.services import PaymentService
from app.modules.users.models import AccountStatus, User, UserRole, VerificationLevel
from app.modules.wallets.services import LedgerService, WalletService
from app.modules.audit_logs.models import AuditLog
import app.modules.system_configs.models  # noqa: F401


@pytest.fixture
def db_session():
    engine = create_engine(
        "sqlite://", poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    with Session(engine, expire_on_commit=False) as session:
        yield session
    Base.metadata.drop_all(engine)
    engine.dispose()


def make_user(session: Session, role: str) -> User:
    token = uuid4().hex
    user = User(
        full_name=f"Refund {role}",
        email=f"{token}@example.test",
        phone_number=f"+201{uuid4().int % 10**9:09d}",
        password_hash="test-hash",
        role=role,
        verification_level=VerificationLevel.BASIC.value,
        account_status=AccountStatus.ACTIVE.value,
    )
    session.add(user)
    session.flush()
    return user


@pytest.fixture
def scenario(db_session):
    customer = make_user(db_session, UserRole.CUSTOMER.value)
    support = make_user(db_session, UserRole.SUPPORT.value)
    biller = Biller(
        name="Refund Demo Biller", code=f"RF_{uuid4().hex[:10].upper()}",
        protocol_type=ProtocolType.REST_JSON.value, is_active=True,
    )
    db_session.add(biller)
    db_session.flush()
    service_row = BillerService(
        biller_id=biller.biller_id, service_name="Mobile Recharge",
        category=ServiceCategory.MOBILE.value,
        required_input_fields={"account_identifier": "phone"},
        min_amount=Decimal("5.00"), max_amount=Decimal("10000.00"),
        supports_live_inquiry=False, is_active=True,
    )
    db_session.add(service_row)
    db_session.flush()
    customer_wallet = WalletService(db_session).create_wallet(customer.user_id)
    LedgerService(db_session).top_up(customer_wallet.wallet_id, Decimal("1000.00"))
    payment = PaymentService(
        db_session, adapter=MockBillerAdapter(PaymentState.COMPLETED.value)
    ).create_payment(
        customer_id=customer.user_id,
        data=SimpleNamespace(
            service_id=service_row.service_id,
            account_identifier="01000000001",
            bill_amount=Decimal("100.00"),
            idempotency_key=f"refund-{uuid4()}",
            agent_id=None,
        ),
    )
    return customer, support, customer_wallet, payment


@pytest.fixture
def actor_box(scenario):
    customer, support, _wallet, _payment = scenario
    return {"user": customer, "customer": customer, "support": support}


@pytest.fixture
def client(db_session, actor_box):
    app = FastAPI()
    app.include_router(refunds_router)

    from app.modules.payments import refunds_router as rr

    def override_db():
        yield db_session

    app.dependency_overrides[rr.get_db] = override_db
    app.dependency_overrides[rr.get_current_user] = lambda: actor_box["user"]
    return TestClient(app)


def submit_refund(client, payment, amount="100.00"):
    return client.post(
        f"/payments/{payment.payment_id}/refunds",
        json={"refund_amount": amount, "reason": "Service was not delivered"},
    )


def approve_refund(client, actor_box, refund_id, decision="Approved"):
    actor_box["user"] = actor_box["support"]
    return client.post(
        f"/refunds/{refund_id}/review",
        json={"decision": decision, "reason": "Reviewed by support"},
    )


def test_partial_refund_credits_bill_principal_only(client, scenario, actor_box, db_session):
    customer, _support, wallet, payment = scenario
    created = submit_refund(client, payment, "40.00")
    assert created.status_code == 201, created.text
    reviewed = approve_refund(client, actor_box, created.json()["refund_id"])
    assert reviewed.status_code == 200, reviewed.text
    assert reviewed.json()["status"] == RefundStatus.APPROVED.value
    balances = WalletService(db_session).get_balances(wallet.wallet_id)
    # Original Completed payment charged 100.00 bill + 1.50 fee; only 40.00 returns.
    assert balances.available_balance == Decimal("938.50")
    assert balances.held_balance == Decimal("0.00")
    db_payment = db_session.get(Payment, payment.payment_id)
    assert db_payment.current_state == PaymentState.COMPLETED.value


def test_full_refund_marks_payment_refunded_but_keeps_fee_non_refundable(
    client, scenario, actor_box, db_session
):
    _customer, _support, wallet, payment = scenario
    created = submit_refund(client, payment, "100.00")
    assert created.status_code == 201, created.text
    reviewed = approve_refund(client, actor_box, created.json()["refund_id"])
    assert reviewed.status_code == 200, reviewed.text
    assert db_session.get(Payment, payment.payment_id).current_state == PaymentState.COMPLETED.value
    balances = WalletService(db_session).get_balances(wallet.wallet_id)
    assert balances.available_balance == Decimal("998.50")
    assert balances.held_balance == Decimal("0.00")


def test_rejected_refund_does_not_credit_wallet(client, scenario, actor_box, db_session):
    _customer, _support, wallet, payment = scenario
    created = submit_refund(client, payment, "25.00")
    assert created.status_code == 201
    reviewed = approve_refund(client, actor_box, created.json()["refund_id"], "Rejected")
    assert reviewed.status_code == 200
    assert reviewed.json()["status"] == RefundStatus.REJECTED.value
    assert WalletService(db_session).get_balances(wallet.wallet_id).available_balance == Decimal("898.50")


def test_service_fee_cannot_be_refunded(client, scenario):
    _customer, _support, _wallet, payment = scenario
    response = submit_refund(client, payment, "101.50")
    assert response.status_code == 409


def test_pending_requests_reserve_refundable_principal(client, scenario):
    _customer, _support, _wallet, payment = scenario
    assert submit_refund(client, payment, "60.00").status_code == 201
    second = submit_refund(client, payment, "50.00")
    assert second.status_code == 409


def test_customer_cannot_request_refund_for_another_customer_payment(
    client, scenario, db_session
):
    other = User(
        full_name="Other Customer", email=f"{uuid4()}@example.test",
        phone_number=f"+201{uuid4().int % 10**9:09d}", password_hash="hash",
        role=UserRole.CUSTOMER.value,
        verification_level=VerificationLevel.BASIC.value,
        account_status=AccountStatus.ACTIVE.value,
    )
    db_session.add(other)
    db_session.flush()
    _customer, _support, _wallet, payment = scenario
    other_payment = Payment(
        reference_number=uuid4().hex, idempotency_key=uuid4().hex,
        customer_id=other.user_id, service_id=payment.service_id,
        account_identifier="other-account", bill_amount=Decimal("50.00"),
        service_fee=Decimal("1.00"), total_amount=Decimal("51.00"),
        current_state=PaymentState.COMPLETED.value,
    )
    db_session.add(other_payment)
    db_session.flush()
    response = client.post(
        f"/payments/{other_payment.payment_id}/refunds",
        json={"refund_amount": "10.00", "reason": "Not delivered"},
    )
    assert response.status_code == 403


def test_customer_cannot_review_refund(client, scenario, actor_box):
    _customer, _support, _wallet, payment = scenario
    created = submit_refund(client, payment, "10.00")
    assert created.status_code == 201
    response = client.post(
        f"/refunds/{created.json()['refund_id']}/review",
        json={"decision": "Approved", "reason": "Not allowed"},
    )
    assert response.status_code == 403


def test_duplicate_review_is_rejected(client, scenario, actor_box):
    _customer, _support, _wallet, payment = scenario
    created = submit_refund(client, payment, "10.00")
    assert created.status_code == 201
    refund_id = created.json()["refund_id"]
    assert approve_refund(client, actor_box, refund_id).status_code == 200
    duplicate = approve_refund(client, actor_box, refund_id)
    assert duplicate.status_code == 409


def test_two_partial_refunds_can_complete_full_bill_refund(
    client, scenario, actor_box, db_session
):
    _customer, _support, wallet, payment = scenario
    first = submit_refund(client, payment, "40.00")
    second = submit_refund(client, payment, "60.00")
    assert first.status_code == second.status_code == 201
    assert approve_refund(client, actor_box, first.json()["refund_id"]).status_code == 200
    assert db_session.get(Payment, payment.payment_id).current_state == PaymentState.COMPLETED.value
    assert approve_refund(client, actor_box, second.json()["refund_id"]).status_code == 200
    assert db_session.get(Payment, payment.payment_id).current_state == PaymentState.COMPLETED.value
    assert WalletService(db_session).get_balances(wallet.wallet_id).available_balance == Decimal("998.50")


def test_refund_request_and_review_are_audited(client, scenario, actor_box, db_session):
    _customer, support, _wallet, payment = scenario
    created = submit_refund(client, payment, "10.00")
    assert created.status_code == 201
    approved = approve_refund(client, actor_box, created.json()["refund_id"])
    assert approved.status_code == 200
    logs = db_session.scalars(
        select(AuditLog).where(AuditLog.entity_id == __import__("uuid").UUID(created.json()["refund_id"]))
    ).all()
    assert {log.action_type for log in logs} == {"REFUND_REQUESTED", "REFUND_APPROVED"}



def test_agent_commission_is_not_reversed_by_customer_refund(db_session):
    customer = make_user(db_session, UserRole.CUSTOMER.value)
    agent = make_user(db_session, UserRole.AGENT.value)
    support = make_user(db_session, UserRole.SUPPORT.value)
    biller = Biller(
        name="Agent Refund Biller", code=f"AG_{uuid4().hex[:10].upper()}",
        protocol_type=ProtocolType.REST_JSON.value, is_active=True,
    )
    db_session.add(biller)
    db_session.flush()
    service_row = BillerService(
        biller_id=biller.biller_id, service_name="Mobile Recharge",
        category=ServiceCategory.MOBILE.value,
        required_input_fields={"account_identifier": "phone"},
        min_amount=Decimal("5.00"), max_amount=Decimal("10000.00"),
        supports_live_inquiry=False, is_active=True,
    )
    db_session.add(service_row)
    db_session.flush()
    customer_wallet = WalletService(db_session).create_wallet(customer.user_id)
    agent_wallet = WalletService(db_session).create_wallet(agent.user_id)
    LedgerService(db_session).top_up(customer_wallet.wallet_id, Decimal("1000.00"))
    payment = PaymentService(
        db_session, adapter=MockBillerAdapter(PaymentState.COMPLETED.value)
    ).create_payment(
        customer_id=customer.user_id,
        data=SimpleNamespace(
            service_id=service_row.service_id, account_identifier="01000000003",
            bill_amount=Decimal("100.00"), idempotency_key=f"agent-{uuid4()}",
            agent_id=agent.user_id,
        ),
    )
    commission_before = WalletService(db_session).get_balances(agent_wallet.wallet_id).available_balance
    assert commission_before == Decimal("0.60")
    refund_service = RefundManagementService(db_session)
    request = refund_service.request_refund(
        payment_id=payment.payment_id, customer=customer,
        amount=Decimal("100.00"), reason="Bill service refunded",
    )
    refund_service.review_refund(
        refund_id=request.refund_id, support_user=support,
        decision=RefundStatus.APPROVED.value, reason="Approved",
    )
    commission_after = WalletService(db_session).get_balances(agent_wallet.wallet_id).available_balance
    assert commission_after == commission_before == Decimal("0.60")
