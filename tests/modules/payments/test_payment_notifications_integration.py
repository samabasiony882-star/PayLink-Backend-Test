from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.core.base import Base
from app.integrations.payment_notifications import PaymentNotificationsAdapter
from app.modules.billers.models import Biller, BillerService, ProtocolType, ServiceCategory
from app.modules.notifications.models import Notification, NotificationStatus
from app.modules.payments.models import Payment, PaymentState
from app.modules.payments.services import PaymentService
from app.modules.users.models import AccountStatus, User, UserRole, VerificationLevel
from app.modules.wallets.models import LedgerEntry
from app.modules.wallets.services import LedgerService, WalletService
import app.modules.audit_logs.models  # noqa: F401 - register all project tables
import app.modules.system_configs.models  # noqa: F401 - register all project tables


class StaticBiller:
    def __init__(self, result: str):
        self.result = result

    def pay(self, **kwargs: object) -> str:
        return self.result


def test_payment_outcomes_create_notifications_without_changing_payment_ledger():
    engine = create_engine(
        "sqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    try:
        with Session(engine) as session:
            customer = User(
                full_name="Test Customer",
                email="customer@example.test",
                phone_number="01000000001",
                password_hash="test-hash",
                role=UserRole.CUSTOMER.value,
                verification_level=VerificationLevel.BASIC.value,
                account_status=AccountStatus.ACTIVE.value,
            )
            biller = Biller(
                name="Test Mobile Biller",
                code="TEST-MOBILE",
                protocol_type=ProtocolType.REST_JSON.value,
                is_active=True,
            )
            session.add_all([customer, biller])
            session.flush()

            service_row = BillerService(
                biller_id=biller.biller_id,
                service_name="Mobile Recharge",
                category=ServiceCategory.MOBILE.value,
                required_input_fields={"account_identifier": "phone"},
                min_amount=Decimal("5.00"),
                max_amount=Decimal("10000.00"),
                supports_live_inquiry=False,
                is_active=True,
            )
            session.add(service_row)
            session.flush()

            wallet = WalletService(session).create_wallet(customer.user_id)
            LedgerService(session).top_up(wallet.wallet_id, Decimal("1000.00"))

            outcomes = [
                (PaymentState.COMPLETED.value, "PAYMENT_COMPLETED"),
                (PaymentState.UNKNOWN.value, "PAYMENT_PROCESSING"),
                (PaymentState.FAILED.value, "PAYMENT_FAILED"),
            ]
            created_payments = []
            for result, _template in outcomes:
                payment = PaymentService(
                    session,
                    adapter=StaticBiller(result),
                    notifier=PaymentNotificationsAdapter(session),
                ).create_payment(
                    customer_id=customer.user_id,
                    data=SimpleNamespace(
                        service_id=service_row.service_id,
                        account_identifier="01000000002",
                        bill_amount=Decimal("100.00"),
                        idempotency_key=f"key-{uuid4()}",
                        agent_id=None,
                    ),
                )
                created_payments.append(payment)

            assert [p.current_state for p in created_payments] == [
                PaymentState.COMPLETED.value,
                PaymentState.UNKNOWN.value,
                PaymentState.REFUNDED.value,
            ]

            notifications = list(
                session.scalars(
                    select(Notification).order_by(Notification.created_at, Notification.channel)
                )
            )
            assert len(notifications) == 6
            assert all(n.status == NotificationStatus.DELIVERED.value for n in notifications)
            assert {
                (n.payment_id, n.template_code) for n in notifications
            } == {
                (created_payments[0].payment_id, "PAYMENT_COMPLETED"),
                (created_payments[1].payment_id, "PAYMENT_PROCESSING"),
                (created_payments[2].payment_id, "PAYMENT_FAILED"),
            }
            assert {n.channel for n in notifications} == {"SMS", "Push"}

            balances = WalletService(session).get_balances_by_user_id(customer.user_id)
            # Completed is charged, Failed is released, Unknown remains held pending reconciliation.
            assert balances.available_balance == Decimal("797.00")
            assert balances.held_balance == Decimal("101.50")
    finally:
        engine.dispose()


def test_aquaco_rejection_reason_is_saved_in_payment_history_and_notifications():
    import json

    from app.modules.payments.models import PaymentStateHistory

    engine = create_engine(
        "sqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)

    error_code = "AMOUNT_EXCEEDS_BILL"
    error_message = "Payment amount is above the outstanding water bill."

    class RejectedAquaCo:
        last_error_code = error_code
        last_error_message = error_message

        def pay(self, **kwargs):
            return PaymentState.FAILED.value

        def query_status(self, **kwargs):
            return PaymentState.UNKNOWN.value

    try:
        with Session(engine) as session:
            customer = User(
                full_name="AquaCo Reason Test",
                email=f"{uuid4()}@example.test",
                phone_number=f"010{uuid4().int % 10**8:08d}",
                password_hash="test-hash",
                role=UserRole.CUSTOMER.value,
                verification_level=VerificationLevel.BASIC.value,
                account_status=AccountStatus.ACTIVE.value,
            )
            biller = Biller(
                name="AquaCo",
                code="AQUACO",
                protocol_type=ProtocolType.SOAP_XML.value,
                is_active=True,
            )
            session.add_all([customer, biller])
            session.flush()

            service_row = BillerService(
                biller_id=biller.biller_id,
                service_name="Water Bill",
                category=ServiceCategory.WATER.value,
                required_input_fields={"account_identifier": "water_number"},
                min_amount=Decimal("5.00"),
                max_amount=Decimal("10000.00"),
                supports_live_inquiry=True,
                is_active=True,
            )
            session.add(service_row)
            session.flush()

            wallet = WalletService(session).create_wallet(customer.user_id)
            LedgerService(session).top_up(wallet.wallet_id, Decimal("1000.00"))

            payment = PaymentService(
                session,
                adapter=RejectedAquaCo(),
                notifier=PaymentNotificationsAdapter(session),
            ).create_payment(
                customer_id=customer.user_id,
                data=SimpleNamespace(
                    service_id=service_row.service_id,
                    account_identifier="WATER-123",
                    bill_amount=Decimal("100.00"),
                    idempotency_key=f"aquaco-reason-{uuid4()}",
                    agent_id=None,
                ),
            )

            assert payment.current_state == PaymentState.REFUNDED.value

            history = session.scalar(
                select(PaymentStateHistory).where(
                    PaymentStateHistory.payment_id == payment.payment_id,
                    PaymentStateHistory.to_state == PaymentState.FAILED.value,
                )
            )

            assert history is not None
            assert error_code in history.reason
            assert error_message in history.reason

            notifications = list(
                session.scalars(
                    select(Notification).where(
                        Notification.payment_id == payment.payment_id
                    )
                )
            )

            assert len(notifications) == 2

            for notification in notifications:
                payload = json.loads(notification.payload)
                assert error_code in payload["reason"]
                assert error_message in payload["reason"]

    finally:
        Base.metadata.drop_all(engine)
        engine.dispose()


def test_sms_failure_retries_three_times_without_affecting_payment():
    from app.modules.notifications.models import (
        NotificationChannel,
        NotificationStatus,
    )
    from app.modules.notifications.providers import (
        MockNotificationProvider,
        NotificationProviderRegistry,
    )
    from app.modules.notifications.services import NotificationService

    engine = create_engine(
        "sqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)

    try:
        with Session(engine) as session:
            customer = User(
                full_name="SMS Retry Test",
                email=f"{uuid4()}@example.test",
                phone_number=f"010{uuid4().int % 10**8:08d}",
                password_hash="test-hash",
                role=UserRole.CUSTOMER.value,
                verification_level=VerificationLevel.BASIC.value,
                account_status=AccountStatus.ACTIVE.value,
            )
            biller = Biller(
                name="Retry Test Biller",
                code=f"SMS_{uuid4().hex[:10].upper()}",
                protocol_type=ProtocolType.REST_JSON.value,
                is_active=True,
            )
            session.add_all([customer, biller])
            session.flush()

            service_row = BillerService(
                biller_id=biller.biller_id,
                service_name="Mobile Recharge",
                category=ServiceCategory.MOBILE.value,
                required_input_fields={"account_identifier": "phone"},
                min_amount=Decimal("5.00"),
                max_amount=Decimal("10000.00"),
                supports_live_inquiry=False,
                is_active=True,
            )
            session.add(service_row)
            session.flush()

            wallet = WalletService(session).create_wallet(customer.user_id)
            LedgerService(session).top_up(wallet.wallet_id, Decimal("1000.00"))

            sms_provider = MockNotificationProvider(
                NotificationChannel.SMS,
                always_fail=True,
            )
            push_provider = MockNotificationProvider(NotificationChannel.PUSH)
            providers = NotificationProviderRegistry(
                [sms_provider, push_provider]
            )

            payment = PaymentService(
                session,
                adapter=StaticBiller(PaymentState.COMPLETED.value),
                notifier=PaymentNotificationsAdapter(
                    session,
                    providers=providers,
                ),
            ).create_payment(
                customer_id=customer.user_id,
                data=SimpleNamespace(
                    service_id=service_row.service_id,
                    account_identifier="01012345678",
                    bill_amount=Decimal("100.00"),
                    idempotency_key=f"sms-retry-{uuid4()}",
                    agent_id=None,
                ),
            )

            assert payment.current_state == PaymentState.COMPLETED.value

            sms_notification = session.scalar(
                select(Notification).where(
                    Notification.payment_id == payment.payment_id,
                    Notification.channel == NotificationChannel.SMS.value,
                )
            )
            push_notification = session.scalar(
                select(Notification).where(
                    Notification.payment_id == payment.payment_id,
                    Notification.channel == NotificationChannel.PUSH.value,
                )
            )

            assert sms_notification is not None
            assert push_notification is not None
            assert sms_notification.status == NotificationStatus.FAILED.value
            assert push_notification.status == NotificationStatus.DELIVERED.value

            ledger_count_before = len(
                list(
                    session.scalars(
                        select(LedgerEntry).where(
                            LedgerEntry.payment_id == payment.payment_id
                        )
                    )
                )
            )

            notification_service = NotificationService(
                session,
                providers,
                max_retries=3,
            )

            for _ in range(3):
                notification_service.retry(sms_notification.notification_id)

            assert sms_notification.status == NotificationStatus.UNDELIVERED.value
            assert sms_notification.retry_count == 3
            assert sms_provider.calls == 4

            session.refresh(payment)
            assert payment.current_state == PaymentState.COMPLETED.value

            ledger_count_after = len(
                list(
                    session.scalars(
                        select(LedgerEntry).where(
                            LedgerEntry.payment_id == payment.payment_id
                        )
                    )
                )
            )
            assert ledger_count_after == ledger_count_before

    finally:
        Base.metadata.drop_all(engine)
        engine.dispose()
