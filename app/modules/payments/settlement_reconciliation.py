"""Import and reconcile biller settlement CSV files."""

from __future__ import annotations

import csv
import io
import logging
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.integrations.payment_notifications import PaymentNotificationsAdapter
from app.modules.audit_logs.models import AuditLog
from app.modules.billers.models import Biller, BillerService
from app.modules.payments.exceptions import PaymentError
from app.modules.payments.models import Payment, PaymentState
from app.modules.payments.services import PaymentService

logger = logging.getLogger(__name__)

REQUIRED_COLUMNS = {
    "reference_number",
    "status",
    "amount",
}

CENT = Decimal("0.01")


class SettlementCSVError(ValueError):
    """Invalid settlement CSV content."""


class SettlementReconciliationService:
    def __init__(
        self,
        session: Session,
        *,
        actor_user_id: UUID,
        notifier: PaymentNotificationsAdapter | None = None,
    ) -> None:
        self.session = session
        self.actor_user_id = actor_user_id
        self.notifier = notifier or PaymentNotificationsAdapter(session)

    @staticmethod
    def _parse_status(raw_status: str) -> str:
        value = raw_status.strip().lower()

        if value in {"success", "paid", "completed"}:
            return PaymentState.COMPLETED.value

        if value in {"failed", "rejected"}:
            return PaymentState.FAILED.value

        raise SettlementCSVError(
            f"Unsupported settlement status: {raw_status!r}"
        )

    @staticmethod
    def _parse_amount(raw_amount: str) -> Decimal:
        try:
            amount = Decimal(raw_amount.strip())
        except (InvalidOperation, AttributeError):
            raise SettlementCSVError("Invalid settlement amount.") from None

        if not amount.is_finite() or amount <= 0:
            raise SettlementCSVError(
                "Settlement amount must be a positive finite number."
            )

        if amount != amount.quantize(CENT):
            raise SettlementCSVError(
                "Settlement amount must have at most two decimal places."
            )

        return amount.quantize(CENT)

    @staticmethod
    def _parse_csv(content: bytes) -> list[dict[str, str]]:
        if not content:
            raise SettlementCSVError("Settlement CSV is empty.")

        if len(content) > 1_000_000:
            raise SettlementCSVError("Settlement CSV exceeds the 1 MB limit.")

        try:
            text = content.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise SettlementCSVError("Settlement CSV must use UTF-8 encoding.") from None

        reader = csv.DictReader(io.StringIO(text))

        if not reader.fieldnames:
            raise SettlementCSVError("Settlement CSV has no header row.")

        headers = [name.strip() for name in reader.fieldnames if name]

        if len(headers) != len(set(headers)):
            raise SettlementCSVError("Settlement CSV contains duplicate columns.")

        missing = REQUIRED_COLUMNS - set(headers)
        if missing:
            raise SettlementCSVError(
                "Missing required columns: " + ", ".join(sorted(missing))
            )

        rows: list[dict[str, str]] = []

        try:
            for row in reader:
                if None in row:
                    raise SettlementCSVError(
                        "A settlement CSV row contains extra columns."
                    )

                normalized = {
                    key.strip(): (value or "").strip()
                    for key, value in row.items()
                    if key is not None
                }

                if not any(normalized.values()):
                    continue

                rows.append(normalized)

        except csv.Error as exc:
            raise SettlementCSVError(
                f"Malformed settlement CSV: {exc}"
            ) from exc

        if not rows:
            raise SettlementCSVError("Settlement CSV has no payment rows.")

        return rows

    def _record_discrepancy(
        self,
        *,
        payment: Payment,
        biller_status: str,
        biller_amount: Decimal,
        reason: str,
    ) -> dict[str, Any]:
        audit_reason = (
            f"Settlement discrepancy: {reason}; "
            f"PayLink={payment.current_state}; "
            f"Biller={biller_status}; "
            f"PayLink amount={payment.bill_amount}; "
            f"Biller amount={biller_amount}."
        )

        existing = self.session.scalar(
            select(AuditLog.audit_id).where(
                AuditLog.action_type == "SETTLEMENT_DISCREPANCY",
                AuditLog.entity_id == payment.payment_id,
                AuditLog.reason == audit_reason,
            )
        )

        if existing is None:
            self.session.add(
                AuditLog(
                    actor_user_id=self.actor_user_id,
                    action_type="SETTLEMENT_DISCREPANCY",
                    entity_type="payment",
                    entity_id=payment.payment_id,
                    old_value={
                        "current_state": payment.current_state,
                        "bill_amount": str(payment.bill_amount),
                    },
                    new_value={
                        "biller_status": biller_status,
                        "biller_amount": str(biller_amount),
                        "reason": reason,
                    },
                    reason=audit_reason,
                )
            )

        return {
            "reference_number": payment.reference_number,
            "paylink_status": payment.current_state,
            "biller_status": biller_status,
            "reason": reason,
        }

    def process(self, content: bytes) -> dict[str, Any]:
        """Process a settlement file in the caller's transaction."""
        rows = self._parse_csv(content)

        report: dict[str, Any] = {
            "rows_processed": 0,
            "matched": 0,
            "resolved": 0,
            "discrepancies": [],
        }

        seen_references: set[str] = set()

        for row in rows:
            reference = row.get("reference_number", "").strip()

            if not reference:
                raise SettlementCSVError(
                    "Every settlement row requires a reference_number."
                )

            if reference in seen_references:
                raise SettlementCSVError(
                    f"Duplicate reference in settlement CSV: {reference}"
                )

            seen_references.add(reference)

            biller_status = self._parse_status(row.get("status", ""))
            biller_amount = self._parse_amount(row.get("amount", ""))

            payment = self.session.scalar(
                select(Payment)
                .where(Payment.reference_number == reference)
                .with_for_update()
            )

            report["rows_processed"] += 1

            if payment is None:
                logger.warning(
                    "Settlement contains an unknown PayLink reference: %s",
                    reference,
                )
                report["discrepancies"].append(
                    {
                        "reference_number": reference,
                        "paylink_status": "NotFound",
                        "biller_status": biller_status,
                        "reason": "unknown_reference",
                    }
                )
                continue

            # The biller amount represents the bill principal, not PayLink's fee.
            if Decimal(payment.bill_amount) != biller_amount:
                report["discrepancies"].append(
                    self._record_discrepancy(
                        payment=payment,
                        biller_status=biller_status,
                        biller_amount=biller_amount,
                        reason="amount_mismatch",
                    )
                )
                continue

            if payment.current_state == PaymentState.UNKNOWN.value:
                PaymentService(
                    self.session,
                    notifier=self.notifier,
                ).resolve_unknown(
                    payment.payment_id,
                    biller_status,
                )

                self.session.add(
                    AuditLog(
                        actor_user_id=self.actor_user_id,
                        action_type="PAYMENT_RECONCILED_FROM_SETTLEMENT",
                        entity_type="payment",
                        entity_id=payment.payment_id,
                        old_value={
                            "current_state": PaymentState.UNKNOWN.value,
                        },
                        new_value={
                            "current_state": biller_status,
                            "biller_amount": str(biller_amount),
                        },
                        reason="Payment resolved from matching biller settlement CSV.",
                    )
                )

                report["resolved"] += 1
                continue

            # A payment the biller refused ends as Refunded (Failed -> Refunded),
            # so Refunded agrees with a biller status of Failed.
            already_refunded_failure = (
                payment.current_state == PaymentState.REFUNDED.value
                and biller_status == PaymentState.FAILED.value
            )

            if payment.current_state == biller_status or already_refunded_failure:
                report["matched"] += 1
                continue

            report["discrepancies"].append(
                self._record_discrepancy(
                    payment=payment,
                    biller_status=biller_status,
                    biller_amount=biller_amount,
                    reason="status_mismatch",
                )
            )

        self.session.flush()
        return report
