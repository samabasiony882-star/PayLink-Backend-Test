from __future__ import annotations

import xml.etree.ElementTree as ET
from decimal import Decimal

import httpx
import pytest

from app.integrations.aquaco import AquaCoSOAPAdapter
from app.modules.payments.models import PaymentState


SOAP_RESPONSE = """<?xml version="1.0" encoding="UTF-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/"
               xmlns:aqua="urn:aquaco:billing:v1">
    <soap:Body>
        <aqua:SubmitWaterPaymentResponse>
            <aqua:ResultCode>00</aqua:ResultCode>
            <aqua:ResultMessage>Payment successful</aqua:ResultMessage>
        </aqua:SubmitWaterPaymentResponse>
    </soap:Body>
</soap:Envelope>
"""


def make_response(code: str, message: str = "Test response") -> str:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
    <soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/"
                   xmlns:aqua="urn:aquaco:billing:v1">
        <soap:Body>
            <aqua:SubmitWaterPaymentResponse>
                <aqua:ResultCode>{code}</aqua:ResultCode>
                <aqua:ResultMessage>{message}</aqua:ResultMessage>
            </aqua:SubmitWaterPaymentResponse>
        </soap:Body>
    </soap:Envelope>
    """


def local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def find_xml_value(xml_body: bytes, wanted_name: str) -> str | None:
    root = ET.fromstring(xml_body)
    for element in root.iter():
        if local_name(element.tag) == wanted_name:
            return element.text
    return None


def build_adapter(handler, delays):
    client = httpx.Client(transport=httpx.MockTransport(handler))
    adapter = AquaCoSOAPAdapter(
        base_url="https://aquaco.mock",
        client=client,
        sleeper=delays.append,
    )
    return adapter, client


def test_aquaco_sends_soap_xml_with_its_own_fields_and_delay():
    captured = {}
    delays = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured["method"] = request.method
        captured["path"] = request.url.path
        captured["headers"] = request.headers
        captured["body"] = request.content
        return httpx.Response(200, text=SOAP_RESPONSE)

    adapter, client = build_adapter(handler, delays)

    try:
        result = adapter.pay(
            biller_code="AQUACO",
            account_identifier="WATER-123",
            amount=Decimal("125.50"),
            reference="PL-AQUA-001",
            timeout_seconds=10.0,
        )

        assert result == PaymentState.COMPLETED.value
        assert captured["method"] == "POST"
        assert captured["path"] == "/soap/billing"
        assert "text/xml" in captured["headers"]["Content-Type"]
        assert captured["headers"]["SOAPAction"] == "SubmitWaterPayment"

        # AquaCo has its own SOAP field names and keeps the EGP amount.
        assert find_xml_value(captured["body"], "accountNumber") == "WATER-123"
        assert find_xml_value(captured["body"], "paymentAmount") == "125.50"
        assert find_xml_value(captured["body"], "clientReference") == "PL-AQUA-001"

        # Default simulated latency is inside the required 2–4 second range.
        assert delays == [2.5]
    finally:
        client.close()


def test_aquaco_amount_exceeds_bill_error_maps_to_failed():
    delays = []

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text=make_response(
                "AMOUNT_EXCEEDS_BILL",
                "Payment amount is above the outstanding bill.",
            ),
        )

    adapter, client = build_adapter(handler, delays)

    try:
        result = adapter.pay(
            biller_code="AQUACO",
            account_identifier="WATER-456",
            amount=Decimal("900.00"),
            reference="PL-AQUA-002",
        )

        assert result == PaymentState.FAILED.value
    finally:
        client.close()


def test_aquaco_success_error_code_maps_to_completed():
    delays = []

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=make_response("00", "Paid"))

    adapter, client = build_adapter(handler, delays)

    try:
        result = adapter.pay(
            biller_code="AQUACO",
            account_identifier="WATER-789",
            amount=Decimal("75.00"),
            reference="PL-AQUA-003",
        )

        assert result == PaymentState.COMPLETED.value
    finally:
        client.close()


def test_aquaco_unrecognized_result_maps_to_unknown():
    delays = []

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=make_response("PROCESSING"))

    adapter, client = build_adapter(handler, delays)

    try:
        result = adapter.pay(
            biller_code="AQUACO",
            account_identifier="WATER-789",
            amount=Decimal("75.00"),
            reference="PL-AQUA-004",
        )

        assert result == PaymentState.UNKNOWN.value
    finally:
        client.close()


def test_aquaco_query_status_uses_soap_and_maps_paid_status():
    captured = {}
    delays = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured["headers"] = request.headers
        captured["body"] = request.content
        return httpx.Response(200, text=make_response("00", "Paid"))

    adapter, client = build_adapter(handler, delays)

    try:
        result = adapter.query_status(
            biller_code="AQUACO",
            reference="PL-AQUA-005",
            timeout_seconds=10.0,
        )

        assert result == PaymentState.COMPLETED.value
        assert captured["headers"]["SOAPAction"] == "GetPaymentStatus"
        assert find_xml_value(captured["body"], "clientReference") == "PL-AQUA-005"
    finally:
        client.close()


def test_aquaco_network_timeout_returns_unknown():
    delays = []

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("AquaCo did not respond")

    adapter, client = build_adapter(handler, delays)

    try:
        result = adapter.pay(
            biller_code="AQUACO",
            account_identifier="WATER-999",
            amount=Decimal("50.00"),
            reference="PL-AQUA-006",
        )

        assert result == PaymentState.UNKNOWN.value
    finally:
        client.close()


def test_aquaco_rejects_latency_outside_required_range():
    with pytest.raises(ValueError):
        AquaCoSOAPAdapter(
            base_url="https://aquaco.mock",
            response_delay_seconds=1.0,
        )

    with pytest.raises(ValueError):
        AquaCoSOAPAdapter(
            base_url="https://aquaco.mock",
            response_delay_seconds=5.0,
        )


def test_registry_routes_electroco_and_aquaco_separately():
    from app.integrations.biller_adapter import (
        BillerAdapterRegistry,
        MockBillerAdapter,
    )
    from app.integrations.electroco import ElectroCoV2Adapter

    electroco = ElectroCoV2Adapter(
        base_url="https://electroco.mock",
        api_secret="test-secret",
    )
    aquaco = AquaCoSOAPAdapter(
        base_url="https://aquaco.mock",
        sleeper=lambda _: None,
    )
    fallback = MockBillerAdapter(PaymentState.UNKNOWN.value)

    registry = BillerAdapterRegistry(
        adapters={
            "ELECTROCO": electroco,
            "AQUACO": aquaco,
        },
        default_adapter=fallback,
    )

    assert registry._resolve("electroco") is electroco
    assert registry._resolve("AQUACO") is aquaco
    assert registry._resolve("UNKNOWN_BILLER") is fallback

    electroco.close()
    aquaco.close()


def test_environment_builder_registers_both_billers():
    from app.integrations.biller_adapter import (
        BillerAdapterRegistry,
        build_biller_adapter_from_env,
    )
    from app.integrations.aquaco import AquaCoSOAPAdapter
    from app.integrations.electroco import ElectroCoV2Adapter

    registry = build_biller_adapter_from_env(
        {
            "PAYLINK_BILLER_ADAPTER_MODE": "unknown",
            "PAYLINK_ELECTROCO_BASE_URL": "https://electroco.mock",
            "PAYLINK_ELECTROCO_API_SECRET": "test-secret",
            "PAYLINK_AQUACO_BASE_URL": "https://aquaco.mock",
            "PAYLINK_AQUACO_RESPONSE_DELAY_SECONDS": "2.5",
        }
    )

    assert isinstance(registry, BillerAdapterRegistry)
    assert isinstance(registry.adapters["ELECTROCO"], ElectroCoV2Adapter)
    assert isinstance(registry.adapters["AQUACO"], AquaCoSOAPAdapter)

    registry.adapters["ELECTROCO"].close()
    registry.adapters["AQUACO"].close()


def test_environment_builder_rejects_incomplete_electroco_configuration():
    from app.integrations.biller_adapter import build_biller_adapter_from_env

    with pytest.raises(ValueError, match="must be configured together"):
        build_biller_adapter_from_env(
            {
                "PAYLINK_ELECTROCO_BASE_URL": "https://electroco.mock",
            }
        )


def test_aquaco_preserves_rejection_code_and_message():
    error_message = "Payment amount is above the outstanding water bill."

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text=make_response("AMOUNT_EXCEEDS_BILL", error_message),
        )

    adapter, client = build_adapter(handler, [])

    try:
        result = adapter.pay(
            biller_code="AQUACO",
            account_identifier="WATER-123",
            amount=Decimal("900.00"),
            reference="PL-AQUA-REASON-001",
        )

        assert result == PaymentState.FAILED.value
        assert adapter.last_error_code == "AMOUNT_EXCEEDS_BILL"
        assert adapter.last_error_message == error_message
    finally:
        client.close()
