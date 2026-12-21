from __future__ import annotations

import hashlib
import hmac
import json
from decimal import Decimal
from urllib.parse import quote

import httpx

from app.modules.payments.models import PaymentState


class ElectroCoV2Adapter:
    """
    ElectroCo API v2 integration.

    Contract:
    - REST/JSON
    - Amounts are sent in piasters.
    - Every request carries an HMAC-SHA256 signature.
    """

    PAYMENT_PATH = "/api/v2/payments"

    def __init__(
        self,
        *,
        base_url: str,
        api_secret: str,
        client: httpx.Client | None = None,
    ) -> None:
        if not base_url.strip():
            raise ValueError("ElectroCo base_url is required.")

        if not api_secret:
            raise ValueError("ElectroCo API secret is required.")

        self.base_url = base_url.rstrip("/")
        self.api_secret = api_secret.encode("utf-8")
        self.client = client or httpx.Client()

    @staticmethod
    def _to_piasters(amount: Decimal) -> int:
        amount = Decimal(amount)

        if not amount.is_finite() or amount <= 0:
            raise ValueError("Amount must be a positive finite Decimal.")

        piasters = amount * Decimal("100")

        if piasters != piasters.to_integral_value():
            raise ValueError("Amount cannot contain fractions of a piaster.")

        return int(piasters)

    def _signature(self, method: str, path: str, body: bytes) -> str:
        canonical = (
            method.encode("utf-8")
            + b"\n"
            + path.encode("utf-8")
            + b"\n"
            + body
        )

        digest = hmac.new(
            self.api_secret,
            canonical,
            hashlib.sha256,
        ).hexdigest()

        return f"sha256={digest}"

    def _send(
        self,
        *,
        method: str,
        path: str,
        body: bytes = b"",
        timeout_seconds: float = 10.0,
    ) -> str:
        headers = {
            "Accept": "application/json",
            "X-API-Version": "2",
            "X-ElectroCo-Signature": self._signature(
                method,
                path,
                body,
            ),
        }

        if method == "POST":
            headers["Content-Type"] = "application/json"

        try:
            response = self.client.request(
                method=method,
                url=f"{self.base_url}{path}",
                content=body,
                headers=headers,
                timeout=timeout_seconds,
            )

            if not 200 <= response.status_code < 300:
                return PaymentState.UNKNOWN.value

            payload = response.json()

            if not isinstance(payload, dict):
                return PaymentState.UNKNOWN.value

            result = str(payload.get("status", "")).strip().lower()

            if result in {"paid", "success", "completed"}:
                return PaymentState.COMPLETED.value

            if result in {"rejected", "failed", "declined"}:
                return PaymentState.FAILED.value

            return PaymentState.UNKNOWN.value

        except (httpx.HTTPError, ValueError):
            # An ambiguous response must not release the customer's held funds.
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
        if biller_code.strip().upper() != "ELECTROCO":
            raise ValueError("ElectroCo adapter received an unsupported biller.")

        payload = {
            "meterId": account_identifier,
            "amountInPiasters": self._to_piasters(amount),
            "paymentReference": reference,
        }

        body = json.dumps(
            payload,
            separators=(",", ":"),
            ensure_ascii=False,
            sort_keys=True,
        ).encode("utf-8")

        return self._send(
            method="POST",
            path=self.PAYMENT_PATH,
            body=body,
            timeout_seconds=timeout_seconds,
        )

    def query_status(
        self,
        *,
        biller_code: str,
        reference: str,
        timeout_seconds: float = 10.0,
    ) -> str:
        if biller_code.strip().upper() != "ELECTROCO":
            raise ValueError("ElectroCo adapter received an unsupported biller.")

        path = f"{self.PAYMENT_PATH}/{quote(reference, safe='')}"

        return self._send(
            method="GET",
            path=path,
            timeout_seconds=timeout_seconds,
        )

    def close(self) -> None:
        self.client.close()
