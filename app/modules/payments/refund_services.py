from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.modules.audit_logs.models import AuditLog
from app.modules.payments.models import (
    Payment, PaymentState, PaymentStateHistory, RefundRequest, RefundStatus,
)
from app.modules.users.models import User
from app.modules.wallets.services import LedgerService, WalletService


class RefundError(Exception):
    pass


class RefundNotFoundError(RefundError):
    pass


class RefundForbiddenError(RefundError):
    pass


class RefundConflictError(RefundError):
    pass


class RefundValidationError(RefundError):
    pass


_CENT = Decimal("0.01")


class RefundManagementService:
    """Own refund rules; caller owns commit/rollback.

    Refundable principal is payment.bill_amount only. Service fees are not
    refunded and already-paid agent commissions are not clawed back. Pending
    requests reserve refundable principal to prevent concurrent over-refunds.
    """

    def __init__(self, session: Session) -> None:
        self.session = session
        self.ledger = LedgerService(session)
        self.wallets = WalletService(session)

    def request_refund(
        self, *, payment_id: UUID, customer: User, amount: Decimal, reason: str
    ) -> RefundRequest:
        payment = self.session.scalar(
            select(Payment).where(Payment.payment_id == payment_id).with_for_update()
        )
        if payment is None:
            raise RefundNotFoundError("Payment not found.")
        if payment.customer_id != customer.user_id:
            raise RefundForbiddenError("You can request a refund only for your own payment.")
        if payment.current_state != PaymentState.COMPLETED.value:
            raise RefundConflictError("Only completed, not-yet-fully-refunded payments are refundable.")

        if not isinstance(amount, Decimal) or not amount.is_finite() or amount <= 0:
            raise RefundValidationError("Refund amount must be a positive finite amount.")
        quantized = amount.quantize(_CENT)
        if quantized != amount:
            raise RefundValidationError("Refund amount must have at most two decimal places.")

        reserved = self.session.scalar(
            select(func.coalesce(func.sum(RefundRequest.refund_amount), 0)).where(
                RefundRequest.payment_id == payment_id,
                RefundRequest.status.in_((RefundStatus.PENDING.value, RefundStatus.APPROVED.value)),
            )
        )
        if Decimal(reserved or 0) + quantized > payment.bill_amount:
            raise RefundConflictError(
                "Requested refunds exceed the refundable bill amount; service fees are non-refundable."
            )

        request = RefundRequest(
            payment_id=payment_id,
            requested_by_user_id=customer.user_id,
            refund_amount=quantized,
            status=RefundStatus.PENDING.value,
            reason=reason.strip(),
        )
        self.session.add(request)
        self.session.flush()
        self.session.add(
            AuditLog(
                actor_user_id=customer.user_id,
                action_type="REFUND_REQUESTED",
                entity_type="refund_request",
                entity_id=request.refund_id,
                old_value=None,
                new_value={"status": RefundStatus.PENDING.value, "refund_amount": str(quantized)},
                reason=reason.strip(),
            )
        )
        self.session.flush()
        return request

    def review_refund(
        self, *, refund_id: UUID, support_user: User, decision: str, reason: str
    ) -> RefundRequest:
        # Read payment_id first, then lock Payment before RefundRequest and Wallet.
        initial = self.session.get(RefundRequest, refund_id)
        if initial is None:
            raise RefundNotFoundError("Refund request not found.")
        payment = self.session.scalar(
            select(Payment).where(Payment.payment_id == initial.payment_id).with_for_update()
        )
        if payment is None:
            raise RefundNotFoundError("Payment not found.")
        request = self.session.scalar(
            select(RefundRequest).where(RefundRequest.refund_id == refund_id).with_for_update()
        )
        if request is None:
            raise RefundNotFoundError("Refund request not found.")
        if request.status != RefundStatus.PENDING.value:
            raise RefundConflictError("This refund request has already been reviewed.")
        if decision not in (RefundStatus.APPROVED.value, RefundStatus.REJECTED.value):
            raise RefundValidationError("Decision must be Approved or Rejected.")

        old_value = {"status": request.status, "refund_amount": str(request.refund_amount)}
        request.reviewed_by_support_id = support_user.user_id
        request.resolved_at = datetime.now(timezone.utc)

        if decision == RefundStatus.APPROVED.value:
            if payment.current_state != PaymentState.COMPLETED.value:
                raise RefundConflictError("Payment is no longer eligible for a refund.")
            wallet = self.wallets.get_wallet_by_user_id(payment.customer_id)
            self.ledger.record_refund(
                wallet.wallet_id,
                payment.payment_id,
                Decimal(request.refund_amount),
                refund_request_id=request.refund_id,
                description=f"Refund request {request.refund_id}",
            )
            request.status = RefundStatus.APPROVED.value
            self.session.flush()
            approved_total = self.session.scalar(
                select(func.coalesce(func.sum(RefundRequest.refund_amount), 0)).where(
                    RefundRequest.payment_id == payment.payment_id,
                    RefundRequest.status == RefundStatus.APPROVED.value,
                )
            )
            if Decimal(approved_total or 0) == Decimal(payment.bill_amount):
                previous = payment.current_state
                payment.current_state = PaymentState.REFUNDED.value
                payment.updated_at = datetime.now(timezone.utc)
                self.session.add(
                    PaymentStateHistory(
                        payment_id=payment.payment_id,
                        from_state=previous,
                        to_state=PaymentState.REFUNDED.value,
                        trigger_event="FullBillRefundApproved",
                        reason="Full bill amount refunded; service fee excluded.",
                    )
                )
        else:
            request.status = RefundStatus.REJECTED.value

        self.session.add(
            AuditLog(
                actor_user_id=support_user.user_id,
                action_type=("REFUND_APPROVED" if decision == RefundStatus.APPROVED.value else "REFUND_REJECTED"),
                entity_type="refund_request",
                entity_id=request.refund_id,
                old_value=old_value,
                new_value={"status": request.status, "refund_amount": str(request.refund_amount)},
                reason=reason.strip(),
            )
        )
        self.session.flush()
        return request
