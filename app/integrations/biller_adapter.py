"""Biller adapter implementations and routing registry."""

from __future__ import annotations

import os
from decimal import Decimal
from typing import Mapping

from app.modules.payments.models import PaymentState
from app.modules.payments.services import BillerAdapter, UnknownBillerAdapter


_ALLOWED_MOCK_RESULTS = {
    PaymentState.COMPLETED.value,
    PaymentState.FAILED.value,
    PaymentState.UNKNOWN.value,
}


class MockBillerAdapter:
    """Deterministic, network-free adapter for local tests and demos."""

    def __init__(
        self,
        result: str,
        status_result: str | None = None,
    ) -> None:
        if result not in _ALLOWED_MOCK_RESULTS:
            raise ValueError("Invalid mock payment result.")

        if status_result is not None and status_result not in _ALLOWED_MOCK_RESULTS:
            raise ValueError("Invalid mock status result.")

        self.result = result
        self.status_result = status_result or result

    def pay(
        self,
        *,
        biller_code: str,
        account_identifier: str,
        amount: Decimal,
        reference: str,
        timeout_seconds: float = 10.0,
    ) -> str:
        return self.result

    def query_status(
        self,
        *,
        biller_code: str,
        reference: str,
        timeout_seconds: float = 10.0,
    ) -> str:
        return self.status_result


class BillerAdapterRegistry:
    """Routes payment operations to the adapter registered for each biller."""

    def __init__(
        self,
        adapters: Mapping[str, BillerAdapter],
        default_adapter: BillerAdapter | None = None,
    ) -> None:
        self.adapters = {
            code.strip().upper(): adapter
            for code, adapter in adapters.items()
        }
        self.default_adapter = default_adapter or UnknownBillerAdapter()

    def _resolve(self, biller_code: str) -> BillerAdapter:
        return self.adapters.get(
            biller_code.strip().upper(),
            self.default_adapter,
        )

    def pay(
        self,
        *,
        biller_code: str,
        account_identifier: str,
        amount: Decimal,
        reference: str,
        timeout_seconds: float = 10.0,
    ) -> str:
        adapter = self._resolve(biller_code)
        result = adapter.pay(
            biller_code=biller_code,
            account_identifier=account_identifier,
            amount=amount,
            reference=reference,
            timeout_seconds=timeout_seconds,
        )
        # Expose the biller's error so the customer SMS can state the reason.
        self.last_error_code = getattr(adapter, "last_error_code", None)
        self.last_error_message = getattr(adapter, "last_error_message", None)
        return result

    def query_status(
        self,
        *,
        biller_code: str,
        reference: str,
        timeout_seconds: float = 10.0,
    ) -> str:
        return self._resolve(biller_code).query_status(
            biller_code=biller_code,
            reference=reference,
            timeout_seconds=timeout_seconds,
        )


def build_biller_adapter_from_env(
    environ: Mapping[str, str] | None = None,
) -> BillerAdapter:
    """Build configured biller adapters; unknown remains the safe default."""
    values = os.environ if environ is None else environ

    mode = values.get("PAYLINK_BILLER_ADAPTER_MODE", "unknown").strip().lower()

    if mode in {"", "unknown"}:
        default_adapter: BillerAdapter = UnknownBillerAdapter()

    elif mode == "mock":
        result = values.get("PAYLINK_MOCK_BILLER_RESULT", "").strip()

        if result not in _ALLOWED_MOCK_RESULTS:
            raise ValueError(
                "When mock mode is enabled, PAYLINK_MOCK_BILLER_RESULT "
                "must be Completed, Failed, or Unknown."
            )

        status_result = values.get(
            "PAYLINK_MOCK_BILLER_STATUS_RESULT",
            result,
        ).strip()

        default_adapter = MockBillerAdapter(
            result,
            status_result=status_result,
        )

    else:
        raise ValueError(
            "PAYLINK_BILLER_ADAPTER_MODE must be 'unknown' or 'mock'."
        )

    adapters: dict[str, BillerAdapter] = {}

    # ElectroCo v2 requires both URL and signing secret.
    electroco_url = values.get("PAYLINK_ELECTROCO_BASE_URL", "").strip()
    electroco_secret = values.get("PAYLINK_ELECTROCO_API_SECRET", "").strip()

    if bool(electroco_url) != bool(electroco_secret):
        raise ValueError(
            "Both PAYLINK_ELECTROCO_BASE_URL and "
            "PAYLINK_ELECTROCO_API_SECRET must be configured together."
        )

    if electroco_url:
        from app.integrations.electroco import ElectroCoV2Adapter

        adapters["ELECTROCO"] = ElectroCoV2Adapter(
            base_url=electroco_url,
            api_secret=electroco_secret,
        )

    # AquaCo uses SOAP/XML and has no signing secret in this mock contract.
    aquaco_url = values.get("PAYLINK_AQUACO_BASE_URL", "").strip()

    if aquaco_url:
        from app.integrations.aquaco import AquaCoSOAPAdapter

        try:
            delay = float(
                values.get("PAYLINK_AQUACO_RESPONSE_DELAY_SECONDS", "2.5")
            )
        except ValueError as exc:
            raise ValueError(
                "PAYLINK_AQUACO_RESPONSE_DELAY_SECONDS must be numeric."
            ) from exc

        adapters["AQUACO"] = AquaCoSOAPAdapter(
            base_url=aquaco_url,
            response_delay_seconds=delay,
        )

    topupnet_url = values.get("PAYLINK_TOPUPNET_BASE_URL", "").strip()

    if topupnet_url:
        from app.integrations.topupnet import TopUpNetAdapter

        adapters["TOPUPNET"] = TopUpNetAdapter(
            base_url=topupnet_url,
        )

    if adapters:
        return BillerAdapterRegistry(
            adapters=adapters,
            default_adapter=default_adapter,
        )

    return default_adapter