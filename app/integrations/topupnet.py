"""TopUpNet asynchronous REST/JSON integration."""

from __future__ import annotations

import json
import logging
from decimal import Decimal

import httpx

from app.modules.payments.models import PaymentState

logger = logging.getLogger(__name__)


class TopUpNetAdapter:
    """Submits mobile top-ups and waits for the asynchronous callback."""

    ENDPOINT = "/api/v1/topups"

    def __init__(
        self,
        *,
        base_url: str,
        client: httpx.Client | None = None,
        callback_url: str | None = None,
    ) -> None:
        if not base_url.strip():
            raise ValueError("TopUpNet base_url is required.")

        self.base_url = base_url.rstrip("/")
        self.client = client or httpx.Client()
        self.callback_url = (callback_url or "").strip()

    @staticmethod
    def _validate_biller_code(biller_code: str) -> None:
        if biller_code.strip().upper() != "TOPUPNET":
            raise ValueError("TopUpNet adapter received an unsupported biller.")

    @staticmethod
    def _format_amount(amount: Decimal) -> str:
        amount = Decimal(amount)

        if not amount.is_finite() or amount <= 0:
            raise ValueError("TopUpNet amount must be a positive finite Decimal.")

        if amount != amount.quantize(Decimal("0.01")):
            raise ValueError("TopUpNet amount cannot have more than 2 decimals.")

        return format(amount, ".2f")

    @staticmethod
    def _map_response(payload: object) -> str:
        if not isinstance(payload, dict):
            return PaymentState.UNKNOWN.value

        result = str(payload.get("status", "")).strip().lower()

        if result in {"accepted", "queued", "processing", "pending"}:
            # Acknowledgement only. The final result arrives through callback.
            return PaymentState.SENT_TO_BILLER.value

        if result in {"success", "completed"}:
            return PaymentState.COMPLETED.value

        if result in {"failed", "rejected"}:
            return PaymentState.FAILED.value

        return PaymentState.UNKNOWN.value

    def pay(
        self,
        *,
        biller_code: str,
        account_identifier: str,
        amount: Decimal,
        reference: str,
        timeout_seconds: float = 10.0,
    ) -> str:
        self._validate_biller_code(biller_code)

        payload = {
            "mobileNumber": account_identifier,
            "amount": self._format_amount(amount),
            "clientReference": reference,
        }
        if self.callback_url:
            payload["callbackUrl"] = self.callback_url

        body = json.dumps(
            payload,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")

        try:
            response = self.client.post(
                f"{self.base_url}{self.ENDPOINT}",
                content=body,
                headers={
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                },
                timeout=timeout_seconds,
            )

            if not 200 <= response.status_code < 300:
                logger.warning(
                    "TopUpNet returned HTTP status %s.",
                    response.status_code,
                )
                return PaymentState.UNKNOWN.value

            return self._map_response(response.json())

        except (httpx.HTTPError, ValueError):
            # Submission may have reached TopUpNet despite a transport error.
            # Keep the funds held until the callback resolves the outcome.
            logger.exception("TopUpNet submission became ambiguous.")
            return PaymentState.UNKNOWN.value

    def query_status(
        self,
        *,
        biller_code: str,
        reference: str,
        timeout_seconds: float = 10.0,
    ) -> str:
        self._validate_biller_code(biller_code)

        # TopUpNet's contract provides the final outcome asynchronously.
        # Do not submit another top-up or invent a status endpoint.
        return PaymentState.UNKNOWN.value

    def close(self) -> None:
        self.client.close()
