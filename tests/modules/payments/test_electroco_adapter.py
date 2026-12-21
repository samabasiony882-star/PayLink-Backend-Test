from __future__ import annotations

import hashlib
import hmac
import json
from decimal import Decimal

import httpx

from app.integrations.electroco import ElectroCoV2Adapter
from app.modules.payments.models import PaymentState


def expected_signature(
    secret: str,
    method: str,
    path: str,
    body: bytes,
) -> str:
    canonical = (
        method.encode()
        + b"\n"
        + path.encode()
        + b"\n"
        + body
    )
    digest = hmac.new(
        secret.encode(),
        canonical,
        hashlib.sha256,
    ).hexdigest()
    return f"sha256={digest}"


def test_electroco_v2_sends_new_fields_piasters_and_signature():
    captured = {}
    secret = "electroco-test-secret"

    def handler(request: httpx.Request) -> httpx.Response:
        captured["method"] = request.method
        captured["path"] = request.url.path
        captured["headers"] = request.headers
        captured["body"] = request.content
        return httpx.Response(200, json={"status": "paid"})

    client = httpx.Client(transport=httpx.MockTransport(handler))

    try:
        adapter = ElectroCoV2Adapter(
            base_url="https://electroco.mock",
            api_secret=secret,
            client=client,
        )

        result = adapter.pay(
            biller_code="ELECTROCO",
            account_identifier="METER-123",
            amount=Decimal("350.00"),
            reference="PL-TEST-001",
            timeout_seconds=10.0,
        )

        payload = json.loads(captured["body"])

        assert result == PaymentState.COMPLETED.value
        assert captured["method"] == "POST"
        assert captured["path"] == "/api/v2/payments"

        # ElectroCo v2 mock contract: new field names.
        assert payload == {
            "meterId": "METER-123",
            "amountInPiasters": 35000,
            "paymentReference": "PL-TEST-001",
        }

        assert captured["headers"]["X-API-Version"] == "2"
        assert captured["headers"]["X-ElectroCo-Signature"] == (
            expected_signature(
                secret,
                "POST",
                "/api/v2/payments",
                captured["body"],
            )
        )
    finally:
        client.close()


def test_electroco_v2_maps_rejected_response_to_failed():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"status": "rejected", "errorCode": "BILL_ALREADY_PAID"},
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))

    try:
        adapter = ElectroCoV2Adapter(
            base_url="https://electroco.mock",
            api_secret="test-secret",
            client=client,
        )

        result = adapter.pay(
            biller_code="ELECTROCO",
            account_identifier="METER-123",
            amount=Decimal("100.00"),
            reference="PL-TEST-002",
            timeout_seconds=10.0,
        )

        assert result == PaymentState.FAILED.value
    finally:
        client.close()


def test_electroco_v2_maps_unrecognized_response_to_unknown():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": "processing"})

    client = httpx.Client(transport=httpx.MockTransport(handler))

    try:
        adapter = ElectroCoV2Adapter(
            base_url="https://electroco.mock",
            api_secret="test-secret",
            client=client,
        )

        result = adapter.pay(
            biller_code="ELECTROCO",
            account_identifier="METER-123",
            amount=Decimal("100.00"),
            reference="PL-TEST-003",
            timeout_seconds=10.0,
        )

        assert result == PaymentState.UNKNOWN.value
    finally:
        client.close()


def test_electroco_v2_status_query_is_signed():
    captured = {}
    secret = "electroco-query-secret"

    def handler(request: httpx.Request) -> httpx.Response:
        captured["method"] = request.method
        captured["path"] = request.url.path
        captured["headers"] = request.headers
        captured["body"] = request.content
        return httpx.Response(200, json={"status": "paid"})

    client = httpx.Client(transport=httpx.MockTransport(handler))

    try:
        adapter = ElectroCoV2Adapter(
            base_url="https://electroco.mock",
            api_secret=secret,
            client=client,
        )

        result = adapter.query_status(
            biller_code="ELECTROCO",
            reference="PL-TEST-004",
            timeout_seconds=10.0,
        )

        assert result == PaymentState.COMPLETED.value
        assert captured["method"] == "GET"
        assert captured["path"] == "/api/v2/payments/PL-TEST-004"
        assert captured["headers"]["X-ElectroCo-Signature"] == (
            expected_signature(
                secret,
                "GET",
                "/api/v2/payments/PL-TEST-004",
                b"",
            )
        )
    finally:
        client.close()


def test_registry_routes_each_biller_to_its_own_adapter():
    from app.integrations.biller_adapter import BillerAdapterRegistry

    class RecordingAdapter:
        def __init__(self, result):
            self.result = result
            self.calls = []

        def pay(self, **kwargs):
            self.calls.append(("pay", kwargs["biller_code"]))
            return self.result

        def query_status(self, **kwargs):
            self.calls.append(("query", kwargs["biller_code"]))
            return self.result

    electroco = RecordingAdapter(PaymentState.COMPLETED.value)
    fallback = RecordingAdapter(PaymentState.UNKNOWN.value)

    registry = BillerAdapterRegistry(
        adapters={"ELECTROCO": electroco},
        default_adapter=fallback,
    )

    assert registry.pay(
        biller_code="electroco",
        account_identifier="METER-123",
        amount=Decimal("50.00"),
        reference="PL-REGISTRY-001",
    ) == PaymentState.COMPLETED.value

    assert registry.pay(
        biller_code="AQUACO",
        account_identifier="WATER-123",
        amount=Decimal("50.00"),
        reference="PL-REGISTRY-002",
    ) == PaymentState.UNKNOWN.value

    assert electroco.calls == [("pay", "electroco")]
    assert fallback.calls == [("pay", "AQUACO")]
