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
from app.modules.audit_logs.models import AuditLog
from app.modules.billers.models import Biller, BillerService, ProtocolType, ServiceCategory
from app.modules.payments import routers as payment_routers
from app.modules.payments.models import Payment, PaymentState
from app.modules.payments.services import PaymentService
from app.modules.users.models import AccountStatus, User, UserRole, VerificationLevel
from app.modules.wallets.models import BalanceBucket, EntryType, LedgerEntry
from app.modules.wallets.services import LedgerService, WalletService


@pytest.fixture
def engine():
    test_engine = create_engine(
        "sqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(test_engine)
    yield test_engine
    Base.metadata.drop_all(test_engine)
    test_engine.dispose()


@pytest.fixture
def session(engine):
    with Session(engine) as db:
        yield db


def make_user(role: str, suffix: str) -> User:
    return User(
        full_name=f"Reconciliation {role}",
        email=f"{suffix}-{uuid4()}@example.test",
        phone_number=f"01{uuid4().int % 10**9:09d}",
        password_hash="test-hash",
        role=role,
        verification_level=VerificationLevel.BASIC.value,
        account_status=AccountStatus.ACTIVE.value,
    )


@pytest.fixture
def actors(session):
    customer = make_user(UserRole.CUSTOMER.value, "customer")
    support = make_user(UserRole.SUPPORT.value, "support")
    admin = make_user(UserRole.ADMIN.value, "admin")
    session.add_all([customer, support, admin])
    session.flush()
    return SimpleNamespace(customer=customer, support=support, admin=admin)


@pytest.fixture
def payment_context(session, actors):
    biller = Biller(
        name="Reconciliation Test Biller",
        code=f"REC_{uuid4().hex[:12].upper()}",
        protocol_type=ProtocolType.REST_JSON.value,
        is_active=True,
    )
    session.add(biller)
    session.flush()

    service_row = BillerService(
        biller_id=biller.biller_id,
        service_name="Test Mobile Recharge",
        category=ServiceCategory.MOBILE.value,
        required_input_fields={"account_identifier": "phone"},
        min_amount=Decimal("5.00"),
        max_amount=Decimal("10000.00"),
        supports_live_inquiry=False,
        is_active=True,
    )
    session.add(service_row)
    session.flush()

    wallet = WalletService(session).create_wallet(actors.customer.user_id)
    LedgerService(session).top_up(wallet.wallet_id, Decimal("1000.00"))

    request_data = SimpleNamespace(
        service_id=service_row.service_id,
        account_identifier="01000000002",
        bill_amount=Decimal("100.00"),
        idempotency_key=f"reconcile-{uuid4()}",
        agent_id=None,
    )
    payment = PaymentService(
        session,
        adapter=MockBillerAdapter(PaymentState.UNKNOWN.value),
    ).create_payment(customer_id=actors.customer.user_id, data=request_data)
    session.commit()

    return SimpleNamespace(payment=payment, wallet=wallet)


@pytest.fixture
def principal(actors):
    return {"user": actors.support}


@pytest.fixture
def client(session, principal):
    test_app = FastAPI()
    test_app.include_router(payment_routers.router)

    def override_db():
        yield session

    test_app.dependency_overrides[payment_routers.get_db] = override_db
    test_app.dependency_overrides[payment_routers.get_current_user] = (
        lambda: principal["user"]
    )
    return TestClient(test_app)


def resolve(client: TestClient, payment_id, result: str = "Failed"):
    return client.post(
        f"/payments/{payment_id}/resolve",
        json={"result": result, "reason": "Biller outcome verified by reconciliation."},
    )


@pytest.mark.parametrize(
    ("result", "expected_available", "expected_held", "expected_state", "ledger_types"),
    [
        (
            "Failed",
            Decimal("1000.00"),
            Decimal("0.00"),
            PaymentState.REFUNDED.value,
            ["Hold", "Hold", "Release", "Release"],
        ),
        (
            "Completed",
            Decimal("898.50"),
            Decimal("0.00"),
            PaymentState.COMPLETED.value,
            ["Hold", "Hold", "FinalCharge", "Fee"],
        ),
    ],
)
def test_support_can_resolve_unknown_payment_and_audit_it(
    client, session, actors, payment_context, result,
    expected_available, expected_held, expected_state, ledger_types,
):
    payment_id = payment_context.payment.payment_id
    response = resolve(client, payment_id, result)

    assert response.status_code == 200, response.text
    assert response.json()["current_state"] == expected_state

    balances = WalletService(session).get_balances(payment_context.wallet.wallet_id)
    assert balances.available_balance == expected_available
    assert balances.held_balance == expected_held

    entries = list(
        session.scalars(
            select(LedgerEntry).where(LedgerEntry.payment_id == payment_id)
        )
    )
    assert sorted(entry.entry_type for entry in entries) == sorted(ledger_types)

    audit = session.scalar(
        select(AuditLog).where(
            AuditLog.entity_id == payment_id,
            AuditLog.action_type == "PAYMENT_RECONCILED",
        )
    )
    assert audit is not None
    assert audit.actor_user_id == actors.support.user_id
    assert audit.old_value == {"current_state": "Unknown"}
    assert audit.new_value == {
        "current_state": expected_state,
        "resolution": result,
    }
    assert audit.reason == "Biller outcome verified by reconciliation."


@pytest.mark.parametrize("role_name", ["admin", "support"])
def test_admin_and_support_can_reconcile(client, actors, principal, payment_context, role_name):
    principal["user"] = getattr(actors, role_name)
    response = resolve(client, payment_context.payment.payment_id, "Failed")
    assert response.status_code == 200, response.text


def test_customer_cannot_reconcile_payment(client, actors, principal, payment_context):
    principal["user"] = actors.customer
    response = resolve(client, payment_context.payment.payment_id, "Failed")
    assert response.status_code == 403


def test_second_resolution_is_rejected_without_duplicate_ledger_or_audit(
    client, session, payment_context
):
    payment_id = payment_context.payment.payment_id
    first = resolve(client, payment_id, "Failed")
    assert first.status_code == 200, first.text

    second = resolve(client, payment_id, "Completed")
    assert second.status_code == 409

    entries = list(
        session.scalars(
            select(LedgerEntry).where(LedgerEntry.payment_id == payment_id)
        )
    )
    assert sum(entry.entry_type == EntryType.RELEASE.value for entry in entries) == 2
    assert session.scalar(
        select(AuditLog.audit_id).where(
            AuditLog.entity_id == payment_id,
            AuditLog.action_type == "PAYMENT_RECONCILED",
        )
    ) is not None
    assert len(list(session.scalars(select(AuditLog).where(AuditLog.entity_id == payment_id)))) == 1


def test_unknown_payment_returns_404(client):
    response = resolve(client, uuid4(), "Failed")
    assert response.status_code == 404


def test_invalid_resolution_result_is_rejected_before_mutation(client, payment_context):
    response = client.post(
        f"/payments/{payment_context.payment.payment_id}/resolve",
        json={"result": "Unknown", "reason": "Still ambiguous"},
    )
    assert response.status_code == 422


def test_blank_reconciliation_reason_is_rejected(client, payment_context):
    response = client.post(
        f"/payments/{payment_context.payment.payment_id}/resolve",
        json={"result": "Failed", "reason": "   "},
    )
    assert response.status_code == 422


# TopUpNet callback tests
import hashlib
import hmac
import json
import logging


@pytest.fixture
def topupnet_payment_context(session, actors):
    biller = Biller(
        name="TopUpNet Test",
        code="TOPUPNET",
        protocol_type=ProtocolType.ASYNC_REST.value,
        is_active=True,
    )
    session.add(biller)
    session.flush()

    service_row = BillerService(
        biller_id=biller.biller_id,
        service_name="Test Mobile Top-up",
        category=ServiceCategory.MOBILE.value,
        required_input_fields={"account_identifier": "phone"},
        min_amount=Decimal("5.00"),
        max_amount=Decimal("10000.00"),
        supports_live_inquiry=False,
        is_active=True,
    )
    session.add(service_row)
    session.flush()

    wallet = WalletService(session).create_wallet(actors.customer.user_id)
    LedgerService(session).top_up(wallet.wallet_id, Decimal("1000.00"))

    request_data = SimpleNamespace(
        service_id=service_row.service_id,
        account_identifier="01012345678",
        bill_amount=Decimal("100.00"),
        idempotency_key=f"topupnet-{uuid4()}",
        agent_id=None,
    )

    payment = PaymentService(
        session,
        adapter=MockBillerAdapter(PaymentState.UNKNOWN.value),
    ).create_payment(
        customer_id=actors.customer.user_id,
        data=request_data,
    )
    session.commit()

    return SimpleNamespace(payment=payment, wallet=wallet)


def make_topupnet_callback(
    client,
    monkeypatch,
    reference,
    result,
    *,
    secret="topupnet-test-secret",
    signature_override=None,
):
    monkeypatch.setenv("PAYLINK_TOPUPNET_CALLBACK_SECRET", secret)

    body = json.dumps(
        {
            "clientReference": reference,
            "status": result,
        },
        separators=(",", ":"),
    ).encode("utf-8")

    signature = signature_override or (
        "sha256="
        + hmac.new(
            secret.encode("utf-8"),
            body,
            hashlib.sha256,
        ).hexdigest()
    )

    return client.post(
        "/payments/callbacks/topupnet",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-TopUpNet-Signature": signature,
        },
    )


def test_topupnet_success_callback_completes_and_settles_payment(
    client,
    session,
    monkeypatch,
    topupnet_payment_context,
):
    context = topupnet_payment_context

    response = make_topupnet_callback(
        client,
        monkeypatch,
        context.payment.reference_number,
        "success",
    )

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "processed"

    session.refresh(context.payment)
    assert context.payment.current_state == PaymentState.COMPLETED.value
    assert context.payment.next_retry_at is None

    balances = WalletService(session).get_balances(context.wallet.wallet_id)
    assert balances.available_balance == Decimal("898.50")
    assert balances.held_balance == Decimal("0.00")


def test_topupnet_failed_callback_releases_held_funds(
    client,
    session,
    monkeypatch,
    topupnet_payment_context,
):
    context = topupnet_payment_context

    response = make_topupnet_callback(
        client,
        monkeypatch,
        context.payment.reference_number,
        "failed",
    )

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "processed"

    session.refresh(context.payment)
    assert context.payment.current_state == PaymentState.REFUNDED.value

    balances = WalletService(session).get_balances(context.wallet.wallet_id)
    assert balances.available_balance == Decimal("1000.00")
    assert balances.held_balance == Decimal("0.00")


def test_duplicate_topupnet_callback_is_ignored_without_second_settlement(
    client,
    session,
    monkeypatch,
    topupnet_payment_context,
    caplog,
):
    context = topupnet_payment_context
    caplog.set_level(logging.WARNING)

    first = make_topupnet_callback(
        client,
        monkeypatch,
        context.payment.reference_number,
        "success",
    )
    assert first.status_code == 200, first.text
    assert first.json()["status"] == "processed"

    entries_after_first = list(
        session.scalars(
            select(LedgerEntry).where(
                LedgerEntry.payment_id == context.payment.payment_id
            )
        )
    )

    second = make_topupnet_callback(
        client,
        monkeypatch,
        context.payment.reference_number,
        "success",
    )

    assert second.status_code == 200, second.text
    assert second.json()["status"] == "ignored"

    entries_after_second = list(
        session.scalars(
            select(LedgerEntry).where(
                LedgerEntry.payment_id == context.payment.payment_id
            )
        )
    )

    assert len(entries_after_second) == len(entries_after_first)
    assert "duplicate" in caplog.text.lower()


def test_topupnet_callback_for_unknown_reference_is_ignored_and_logged(
    client,
    monkeypatch,
    caplog,
):
    caplog.set_level(logging.WARNING)

    response = make_topupnet_callback(
        client,
        monkeypatch,
        "PL-DOES-NOT-EXIST",
        "success",
    )

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "ignored"
    assert "unknown" in caplog.text.lower()


def test_topupnet_callback_rejects_invalid_signature(
    client,
    session,
    monkeypatch,
    topupnet_payment_context,
):
    context = topupnet_payment_context

    response = make_topupnet_callback(
        client,
        monkeypatch,
        context.payment.reference_number,
        "success",
        signature_override="sha256=invalid-signature",
    )

    assert response.status_code == 401

    session.refresh(context.payment)
    assert context.payment.current_state == PaymentState.UNKNOWN.value

    balances = WalletService(session).get_balances(context.wallet.wallet_id)
    assert balances.held_balance == Decimal("101.50")
    assert balances.available_balance == Decimal("898.50")


# Settlement CSV reconciliation tests

def upload_settlement_csv(client, csv_content: str):
    return client.post(
        "/payments/reconciliation/settlement",
        content=csv_content.encode("utf-8"),
        headers={"Content-Type": "text/csv"},
    )


def test_settlement_csv_flags_success_when_paylink_says_failed(
    client,
    session,
    payment_context,
):
    payment = payment_context.payment

    # Prepare the local payment as Failed.
    PaymentService(session).resolve_unknown(
        payment.payment_id,
        PaymentState.FAILED.value,
    )
    session.commit()

    balances_before = WalletService(session).get_balances(
        payment_context.wallet.wallet_id
    )

    csv_content = (
        "reference_number,status,amount\n"
        f"{payment.reference_number},success,100.00\n"
    )

    response = upload_settlement_csv(client, csv_content)

    assert response.status_code == 200, response.text
    report = response.json()

    assert report["rows_processed"] == 1
    assert report["matched"] == 0
    assert report["resolved"] == 0
    assert len(report["discrepancies"]) == 1

    discrepancy = report["discrepancies"][0]
    assert discrepancy["reference_number"] == payment.reference_number
    assert discrepancy["paylink_status"] == PaymentState.REFUNDED.value
    assert discrepancy["biller_status"] == PaymentState.COMPLETED.value
    assert discrepancy["reason"] == "status_mismatch"

    session.refresh(payment)
    assert payment.current_state == PaymentState.REFUNDED.value

    balances_after = WalletService(session).get_balances(
        payment_context.wallet.wallet_id
    )
    assert balances_after.available_balance == balances_before.available_balance
    assert balances_after.held_balance == balances_before.held_balance

    audit = session.scalar(
        select(AuditLog).where(
            AuditLog.entity_id == payment.payment_id,
            AuditLog.action_type == "SETTLEMENT_DISCREPANCY",
        )
    )
    assert audit is not None
    assert audit.actor_user_id is not None


def test_settlement_csv_resolves_unknown_payment_as_completed(
    client,
    session,
    payment_context,
):
    payment = payment_context.payment

    csv_content = (
        "reference_number,status,amount\n"
        f"{payment.reference_number},success,100.00\n"
    )

    response = upload_settlement_csv(client, csv_content)

    assert response.status_code == 200, response.text
    report = response.json()

    assert report["rows_processed"] == 1
    assert report["resolved"] == 1
    assert report["matched"] == 0
    assert report["discrepancies"] == []

    session.refresh(payment)
    assert payment.current_state == PaymentState.COMPLETED.value
    assert payment.next_retry_at is None

    balances = WalletService(session).get_balances(
        payment_context.wallet.wallet_id
    )
    assert balances.available_balance == Decimal("898.50")
    assert balances.held_balance == Decimal("0.00")

    audit = session.scalar(
        select(AuditLog).where(
            AuditLog.entity_id == payment.payment_id,
            AuditLog.action_type == "PAYMENT_RECONCILED_FROM_SETTLEMENT",
        )
    )
    assert audit is not None


def test_reuploading_same_settlement_file_does_not_duplicate_discrepancy_audit(
    client,
    session,
    payment_context,
):
    payment = payment_context.payment

    PaymentService(session).resolve_unknown(
        payment.payment_id,
        PaymentState.FAILED.value,
    )
    session.commit()

    csv_content = (
        "reference_number,status,amount\n"
        f"{payment.reference_number},success,100.00\n"
    )

    first = upload_settlement_csv(client, csv_content)
    second = upload_settlement_csv(client, csv_content)

    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text

    audit_rows = list(
        session.scalars(
            select(AuditLog).where(
                AuditLog.entity_id == payment.payment_id,
                AuditLog.action_type == "SETTLEMENT_DISCREPANCY",
            )
        )
    )
    assert len(audit_rows) == 1


def test_settlement_csv_rejects_missing_required_columns(client):
    response = upload_settlement_csv(
        client,
        "reference_number,status\nPL-123,success\n",
    )

    assert response.status_code == 422


def test_customer_cannot_upload_settlement_csv(
    client,
    actors,
    principal,
):
    principal["user"] = actors.customer

    response = upload_settlement_csv(
        client,
        "reference_number,status,amount\nPL-123,success,100.00\n",
    )

    assert response.status_code == 403
