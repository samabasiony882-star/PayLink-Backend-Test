"""Payment orchestration using the existing Wallet/Ledger service contract.

This module owns neither the SQLAlchemy transaction nor the Notifications
implementation. The request/caller commits or rolls back. Notifications are
emitted through an injected outcome-notifier adapter and must never make a
financial payment fail.
"""
from __future__ import annotations

import logging
import secrets
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Callable, Protocol
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.modules.billers.models import Biller, BillerService, ServiceCategory
from app.modules.payments.exceptions import (
    IdempotencyConflictError,
    InvalidPaymentTransitionError,
    PaymentLimitError,
    PaymentNotFoundError,
    PaymentValidationError,
    VelocityLimitExceededError,
)
from app.modules.payments.models import Payment, PaymentState, PaymentStateHistory
from app.modules.system_configs.models import SystemConfig
from app.modules.users.models import AccountStatus, User, UserRole, VerificationLevel
from app.modules.wallets.exceptions import (
    InsufficientAvailableBalanceError,
    WalletError,
    WalletNotFoundError,
)
from app.modules.wallets.services import LedgerService, WalletService

logger = logging.getLogger(__name__)
CENT = Decimal("0.01")
BILLER_TIMEOUT_SECONDS = 10.0
ALLOWED_TRANSITIONS = {
    PaymentState.INITIATED.value: {PaymentState.FUNDS_HELD.value, PaymentState.REJECTED.value},
    PaymentState.FUNDS_HELD.value: {PaymentState.SENT_TO_BILLER.value},
    PaymentState.SENT_TO_BILLER.value: {
        PaymentState.COMPLETED.value,
        PaymentState.FAILED.value,
        PaymentState.UNKNOWN.value,
    },
    PaymentState.UNKNOWN.value: {PaymentState.COMPLETED.value, PaymentState.FAILED.value},
    PaymentState.FAILED.value: {PaymentState.REFUNDED.value},
    PaymentState.COMPLETED.value: set(),
    PaymentState.REJECTED.value: set(),
    PaymentState.REFUNDED.value: set(),
}


class BillerAdapter(Protocol):
    def pay(
        self,
        *,
        biller_code: str,
        account_identifier: str,
        amount: Decimal,
        reference: str,
        timeout_seconds: float,
    ) -> str:
        ...

    def query_status(
        self,
        *,
        biller_code: str,
        reference: str,
        timeout_seconds: float,
    ) -> str:
        ...


class PaymentOutcomeNotifier(Protocol):
    def notify_payment_outcome(self, payment: Payment) -> None: ...



class UnknownBillerAdapter:
    """Safe default: no real integration means the payment remains Unknown."""

    def pay(self, **kwargs: object) -> str:
        return PaymentState.UNKNOWN.value

    def query_status(
        self,
        *,
        biller_code: str,
        reference: str,
        timeout_seconds: float = 10.0,
    ) -> str:
        return PaymentState.UNKNOWN.value



class PaymentService:
    def __init__(
        self,
        session: Session,
        adapter: BillerAdapter | None = None,
        notifier: PaymentOutcomeNotifier | None = None,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.session = session
        self.adapter = adapter or UnknownBillerAdapter()
        self.notifier = notifier
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.wallets = WalletService(session)
        self.ledger = LedgerService(session)

    @staticmethod
    def _same_request(existing: Payment, data: PaymentCreateLike) -> bool:
        return (
            existing.service_id == data.service_id
            and existing.account_identifier == data.account_identifier.strip()
            and existing.bill_amount == Decimal(data.bill_amount).quantize(CENT)
            and existing.agent_id == data.agent_id
        )

    def _now_utc(self) -> datetime:
        now = self.clock()
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        return now.astimezone(timezone.utc)

    def _config_integer(self, key: str, default: int) -> int:
        config = self.session.get(SystemConfig, key)
        if config is None:
            return default

        try:
            value = int(config.config_value)
            return value if value > 0 else default
        except (TypeError, ValueError):
            logger.warning(
                "Invalid integer system config %s; using default %s",
                key,
                default,
            )
            return default

    def _promotion_is_active(self, biller_code: str | None) -> bool:
        if not biller_code:
            return False

        prefix = f"promo.{biller_code.strip().lower()}"
        start_config = self.session.get(SystemConfig, f"{prefix}.start_date")
        end_config = self.session.get(SystemConfig, f"{prefix}.end_date")

        # A promotion is valid only when both inclusive dates are configured.
        if start_config is None or end_config is None:
            return False

        try:
            start_date = date.fromisoformat(start_config.config_value)
            end_date = date.fromisoformat(end_config.config_value)
        except (TypeError, ValueError):
            logger.warning(
                "Invalid promotion dates configured for biller %s",
                biller_code,
            )
            return False

        if start_date > end_date:
            logger.warning(
                "Promotion start date is after end date for biller %s",
                biller_code,
            )
            return False

        today = self._now_utc().date()
        return start_date <= today <= end_date

    def _fee(
        self,
        category: str,
        amount: Decimal,
        biller_code: str | None = None,
    ) -> Decimal:
        if category in (
            ServiceCategory.ELECTRICITY.value,
            ServiceCategory.WATER.value,
        ):
            fee = Decimal("2.50")
        elif category == ServiceCategory.MOBILE.value:
            fee = max(Decimal("1.00"), amount * Decimal("0.015"))
        elif category == ServiceCategory.INTERNET.value:
            fee = (
                Decimal("2.00")
                if amount <= Decimal("200.00")
                else Decimal("4.00")
            )
        else:
            raise PaymentValidationError(
                "Unsupported biller service category"
            )

        if self._promotion_is_active(biller_code):
            fee = Decimal("0.00")

        return fee.quantize(CENT, rounding=ROUND_HALF_UP)

    def _transition(
        self, payment: Payment, target: str, event: str, reason: str | None = None
    ) -> None:
        source = payment.current_state
        if target not in ALLOWED_TRANSITIONS.get(source, set()):
            raise InvalidPaymentTransitionError(
                f"Transition {source} -> {target} is not allowed"
            )
        payment.current_state = target
        payment.updated_at = datetime.now(timezone.utc)
        self.session.add(
            PaymentStateHistory(
                payment_id=payment.payment_id,
                from_state=source,
                to_state=target,
                trigger_event=event,
                reason=reason,
            )
        )

    def _check_limits(self, customer: User, bill_amount: Decimal) -> None:
        minimum, maximum = Decimal("5.00"), Decimal("10000.00")
        daily_limit = (
            Decimal("30000.00")
            if customer.verification_level == VerificationLevel.VERIFIED.value
            else Decimal("5000.00")
        )
        if bill_amount < minimum or bill_amount > maximum:
            raise PaymentLimitError(
                f"Bill amount must be between {minimum} and {maximum} EGP"
            )
        now = self._now_utc()
        day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        used = self.session.scalar(
            select(func.coalesce(func.sum(Payment.bill_amount), 0)).where(
                Payment.customer_id == customer.user_id,
                Payment.created_at >= day_start,
                Payment.current_state.notin_(
                    [
                        PaymentState.REJECTED.value,
                        PaymentState.FAILED.value,
                        PaymentState.REFUNDED.value,
                    ]
                ),
            )
        )
        if Decimal(used or 0) + bill_amount > daily_limit:
            raise PaymentLimitError("Daily payment limit exceeded")

    def _check_velocity(self, customer: User, now: datetime) -> None:
        max_payments = self._config_integer("velocity.max_payments", 5)
        window_start = now - timedelta(seconds=60)

        recent_count = self.session.scalar(
            select(func.count(Payment.payment_id)).where(
                Payment.customer_id == customer.user_id,
                Payment.created_at >= window_start,
                Payment.created_at <= now,
            )
        ) or 0

        # The next payment would exceed the configured threshold.
        if recent_count >= max_payments:
            customer.account_status = AccountStatus.BLOCKED.value
            customer.blocked_until = now + timedelta(minutes=10)
            self.session.flush()

            raise VelocityLimitExceededError(
                "Too many payment attempts. "
                "Account temporarily blocked for 10 minutes."
            )

    def _notify_outcome(self, payment: Payment) -> None:
        if self.notifier is None:
            return
        if payment.current_state not in {
            PaymentState.COMPLETED.value,
            PaymentState.FAILED.value,
            PaymentState.UNKNOWN.value,
        }:
            return
        try:
            self.notifier.notify_payment_outcome(payment)
        except Exception:
            # A notification failure must never reverse or fail a financial payment.
            logger.exception("Payment outcome notification failed for %s", payment.payment_id)

    def _fail_and_refund(
        self,
        payment: Payment,
        wallet_id: UUID,
        event: str,
        reason: str | None,
        description: str,
    ) -> None:
        """SentToBiller/Unknown -> Failed -> release hold -> Refunded."""
        self._transition(payment, PaymentState.FAILED.value, event, reason)
        self.ledger.release_held_funds(
            wallet_id, payment.payment_id, description=description
        )
        self.session.flush()
        # Notify while the state is still Failed so the customer gets the reason.
        self._notify_outcome(payment)
        self._transition(payment, PaymentState.REFUNDED.value, "HeldFundsReleased")
        self.session.flush()

    def create_payment(
        self,
        *,
        customer_id: UUID,
        data: PaymentCreateLike,
        adapter_result: str | None = None,
    ) -> Payment:
        # Lock the customer row so concurrent payment requests for the same
        # customer are serialized by PostgreSQL.
        customer = self.session.scalar(
            select(User)
            .where(User.user_id == customer_id)
            .with_for_update()
        )

        if customer is None or customer.role != UserRole.CUSTOMER.value:
            raise PaymentValidationError("Customer account not found")

        # Check idempotency before blocking checks: a repeat request must return
        # its original payment and must not count as another attempt.
        existing = self.session.scalar(
            select(Payment).where(
                Payment.customer_id == customer_id,
                Payment.idempotency_key == data.idempotency_key,
            )
        )

        if existing is not None:
            if not self._same_request(existing, data):
                raise IdempotencyConflictError(
                    "Idempotency key was already used with different request data"
                )
            return existing

        now = self._now_utc()

        if customer.account_status == AccountStatus.BLOCKED.value:
            blocked_until = customer.blocked_until

            if blocked_until is None:
                raise PaymentValidationError(
                    "Customer account is currently blocked"
                )

            if blocked_until.tzinfo is None:
                blocked_until = blocked_until.replace(tzinfo=timezone.utc)

            if blocked_until > now:
                raise PaymentValidationError(
                    "Customer account is temporarily blocked"
                )

            # Automatically reactivate an expired temporary velocity block.
            customer.account_status = AccountStatus.ACTIVE.value
            customer.blocked_until = None
            self.session.flush()

        elif customer.account_status != AccountStatus.ACTIVE.value:
            raise PaymentValidationError("Customer account is not active")

        service = self.session.get(BillerService, data.service_id)
        if service is None or not service.is_active:
            raise PaymentValidationError(
                "Biller service not found or inactive"
            )

        biller = self.session.get(Biller, service.biller_id)
        if biller is None or not biller.is_active:
            raise PaymentValidationError(
                "Biller not found or inactive"
            )

        amount = Decimal(data.bill_amount).quantize(CENT)

        if amount < service.min_amount or amount > service.max_amount:
            raise PaymentValidationError(
                "Bill amount is outside the service's configured range"
            )

        self._check_limits(customer, amount)
        self._check_velocity(customer, now)

        agent = None
        if data.agent_id is not None:
            agent = self.session.get(User, data.agent_id)
            if (
                agent is None
                or agent.role != UserRole.AGENT.value
                or agent.account_status != AccountStatus.ACTIVE.value
            ):
                raise PaymentValidationError("Active agent account not found")

        fee = self._fee(service.category, amount, biller.code)
        payment = Payment(
            reference_number=f"PL-{secrets.token_hex(12).upper()}",
            idempotency_key=data.idempotency_key,
            customer_id=customer_id,
            agent_id=data.agent_id,
            service_id=service.service_id,
            account_identifier=data.account_identifier.strip(),
            bill_amount=amount,
            service_fee=fee,
            total_amount=amount + fee,
            current_state=PaymentState.INITIATED.value,
            retry_count=0,
            created_at=now,
        )
        self.session.add(payment)
        self.session.flush()
        self.session.add(
            PaymentStateHistory(
                payment_id=payment.payment_id,
                from_state=None,
                to_state=PaymentState.INITIATED.value,
                trigger_event="PaymentCreated",
            )
        )

        try:
            customer_wallet = self.wallets.get_wallet_by_user_id(customer_id)
            self.ledger.hold_funds(
                customer_wallet.wallet_id,
                payment.payment_id,
                description="Hold funds for bill payment",
            )
        except InsufficientAvailableBalanceError:
            self._transition(payment, PaymentState.REJECTED.value, "InsufficientFunds")
            self.session.flush()
            return payment
        except WalletNotFoundError as exc:
            raise PaymentValidationError("Customer wallet not found") from exc
        except WalletError as exc:
            raise PaymentValidationError(f"Unable to hold wallet funds: {exc}") from exc

        self._transition(payment, PaymentState.FUNDS_HELD.value, "FundsHeld")
        self._transition(payment, PaymentState.SENT_TO_BILLER.value, "BillerSubmissionStarted")
        # Persist the hold and SentToBiller BEFORE calling the biller, so a
        # crash during the call cannot erase a payment the biller may receive.
        self.session.commit()
        try:
            result = adapter_result or self.adapter.pay(
                biller_code=biller.code if biller else "",
                account_identifier=payment.account_identifier,
                amount=payment.bill_amount,
                reference=payment.reference_number,
                timeout_seconds=10.0,
            )
        except Exception as exc:
            # An ambiguous transport failure is Unknown; leave the hold in place
            # for a later callback/reconciliation instead of rolling back the hold.
            logger.warning("Biller submission became ambiguous: %s", exc)
            result = PaymentState.UNKNOWN.value

        # The commit released the row lock: lock again and re-read the state,
        # because a callback may have finished the payment in the meantime.
        payment = self.session.scalar(
            select(Payment)
            .where(Payment.payment_id == payment.payment_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if payment.current_state != PaymentState.SENT_TO_BILLER.value:
            return payment

        if result == PaymentState.COMPLETED.value:
            self._transition(payment, PaymentState.COMPLETED.value, "BillerConfirmed")
            agent_wallet_id = None
            if agent is not None:
                try:
                    agent_wallet_id = self.wallets.get_wallet_by_user_id(agent.user_id).wallet_id
                except WalletNotFoundError as exc:
                    raise PaymentValidationError("Agent wallet not found") from exc
            self.ledger.settle_completed_payment(
                customer_wallet.wallet_id,
                payment.payment_id,
                agent_wallet_id=agent_wallet_id,
                description="Settle completed bill payment",
            )
        elif result == PaymentState.FAILED.value:
            error_code = getattr(self.adapter, "last_error_code", None)
            error_message = getattr(self.adapter, "last_error_message", None)

            error_details = " - ".join(
                str(value).strip()
                for value in (error_code, error_message)
                if value
            )

            failure_reason = (
                f"Biller rejected payment: {error_details}"
                if error_details
                else "Biller rejected payment."
            )

            self._fail_and_refund(
                payment,
                customer_wallet.wallet_id,
                "BillerRejected",
                failure_reason,
                "Release failed bill payment hold",
            )
        elif result == PaymentState.SENT_TO_BILLER.value:
            # Accepted by an asynchronous biller: keep the hold and wait
            # for the callback.
            pass
        else:
            self._transition(
                payment,
                PaymentState.UNKNOWN.value,
                "BillerResultUnknown",
                "Biller response was not conclusive",
            )

            payment.next_retry_at = (
                datetime.now(timezone.utc) + timedelta(minutes=1)
            )
        self.session.flush()
        self._notify_outcome(payment)
        return payment

    def get_payment(self, payment_id: UUID, *, customer_id: UUID | None = None) -> Payment:
        stmt = select(Payment).where(Payment.payment_id == payment_id)
        if customer_id is not None:
            stmt = stmt.where(Payment.customer_id == customer_id)
        payment = self.session.scalar(stmt)
        if payment is None:
            raise PaymentNotFoundError("Payment not found")
        return payment

    def resolve_unknown(self, payment_id: UUID, result: str) -> Payment:
        payment = self.session.scalar(
            select(Payment)
            .where(Payment.payment_id == payment_id)
            .with_for_update()
        )
        if payment is None:
            raise PaymentNotFoundError("Payment not found")
        if payment.current_state != PaymentState.UNKNOWN.value or result not in (
            PaymentState.COMPLETED.value,
            PaymentState.FAILED.value,
        ):
            raise InvalidPaymentTransitionError(
                "Only Unknown payments can be resolved to Completed or Failed"
            )

        payment.next_retry_at = None
        try:
            customer_wallet = self.wallets.get_wallet_by_user_id(payment.customer_id)
        except WalletNotFoundError as exc:
            raise PaymentValidationError("Customer wallet not found") from exc
        if result == PaymentState.FAILED.value:
            self._fail_and_refund(
                payment,
                customer_wallet.wallet_id,
                "BillerReconciliation",
                None,
                "Release reconciled failed payment hold",
            )
        else:
            self._transition(payment, result, "BillerReconciliation")
            agent_wallet_id = None
            if payment.agent_id is not None:
                try:
                    agent_wallet_id = self.wallets.get_wallet_by_user_id(payment.agent_id).wallet_id
                except WalletNotFoundError as exc:
                    raise PaymentValidationError("Agent wallet not found") from exc
            self.ledger.settle_completed_payment(
                customer_wallet.wallet_id,
                payment.payment_id,
                agent_wallet_id=agent_wallet_id,
                description="Settle reconciled completed payment",
            )
        self.session.flush()
        self._notify_outcome(payment)
        return payment


    def resolve_topupnet_callback(
        self,
        *,
        reference: str,
        result: str,
    ) -> tuple[Payment | None, bool]:
        """Resolve a TopUpNet callback exactly once under a payment row lock.

        Returns:
            (None, False): payment reference does not exist or is not TopUpNet.
            (payment, False): duplicate or ineligible callback.
            (payment, True): callback processed successfully.
        """
        if result not in {
            PaymentState.COMPLETED.value,
            PaymentState.FAILED.value,
        }:
            raise PaymentValidationError("Invalid TopUpNet callback result.")

        payment = self.session.scalar(
            select(Payment)
            .where(Payment.reference_number == reference)
            .with_for_update()
        )

        if payment is None:
            return None, False

        service = self.session.get(BillerService, payment.service_id)
        if service is None:
            return None, False

        biller = self.session.get(Biller, service.biller_id)
        if biller is None or biller.code.strip().upper() != "TOPUPNET":
            return None, False

        terminal_states = {
            PaymentState.COMPLETED.value,
            PaymentState.FAILED.value,
            PaymentState.REJECTED.value,
            PaymentState.REFUNDED.value,
        }

        if payment.current_state in terminal_states:
            return payment, False

        if payment.current_state not in {
            PaymentState.SENT_TO_BILLER.value,
            PaymentState.UNKNOWN.value,
        }:
            return payment, False

        payment.next_retry_at = None

        try:
            customer_wallet = self.wallets.get_wallet_by_user_id(
                payment.customer_id
            )
        except WalletNotFoundError as exc:
            raise PaymentValidationError(
                "Customer wallet not found"
            ) from exc

        if result == PaymentState.FAILED.value:
            self._fail_and_refund(
                payment,
                customer_wallet.wallet_id,
                "TopUpNetCallback",
                "Final result received from TopUpNet.",
                "Release failed TopUpNet payment hold",
            )
        else:
            self._transition(
                payment,
                result,
                "TopUpNetCallback",
                "Final result received from TopUpNet.",
            )
            agent_wallet_id = None

            if payment.agent_id is not None:
                try:
                    agent_wallet_id = self.wallets.get_wallet_by_user_id(
                        payment.agent_id
                    ).wallet_id
                except WalletNotFoundError as exc:
                    raise PaymentValidationError(
                        "Agent wallet not found"
                    ) from exc

            self.ledger.settle_completed_payment(
                customer_wallet.wallet_id,
                payment.payment_id,
                agent_wallet_id=agent_wallet_id,
                description="Settle completed TopUpNet payment",
            )

        self.session.flush()
        self._notify_outcome(payment)

        return payment, True


class PaymentCreateLike(Protocol):
    service_id: UUID
    account_identifier: str
    bill_amount: Decimal
    idempotency_key: str
    agent_id: UUID | None
