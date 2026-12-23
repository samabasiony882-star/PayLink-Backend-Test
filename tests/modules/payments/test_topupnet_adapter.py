from __future__ import annotations

import json
from decimal import Decimal

import httpx
import pytest

from app.integrations.topupnet import TopUpNetAdapter
from app.modules.payments.models import PaymentState


def test_accepted_acknowledgement_stays_sent_to_biller_and_sends_json():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["method"] = request.method
        captured["path"] = request.url.path
        captured["headers"] = request.headers
        captured["body"] = request.content

        return httpx.Response(202, json={"status": "accepted"})

    client = httpx.Client(transport=httpx.MockTransport(handler))

    try:
        adapter = TopUpNetAdapter(
            base_url="https://topupnet.mock",
            client=client,
        )

        result = adapter.pay(
            biller_code="TOPUPNET",
            account_identifier="01012345678",
            amount=Decimal("100.00"),
            reference="PL-TOPUP-001",
            timeout_seconds=10.0,
        )

        assert result == PaymentState.SENT_TO_BILLER.value
        assert captured["method"] == "POST"
        assert captured["path"] == "/api/v1/topups"
        assert "application/json" in captured["headers"]["Content-Type"]

        assert json.loads(captured["body"]) == {
            "mobileNumber": "01012345678",
            "amount": "100.00",
            "clientReference": "PL-TOPUP-001",
        }
    finally:
        client.close()


def test_topupnet_does_not_treat_accepted_as_completed():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": "accepted"})

    client = httpx.Client(transport=httpx.MockTransport(handler))

    try:
        adapter = TopUpNetAdapter(
            base_url="https://topupnet.mock",
            client=client,
        )

        result = adapter.pay(
            biller_code="TOPUPNET",
            account_identifier="01012345678",
            amount=Decimal("50.00"),
            reference="PL-TOPUP-002",
        )

        assert result != PaymentState.COMPLETED.value
        assert result == PaymentState.SENT_TO_BILLER.value
    finally:
        client.close()


def test_topupnet_network_timeout_returns_unknown():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("TopUpNet did not respond")

    client = httpx.Client(transport=httpx.MockTransport(handler))

    try:
        adapter = TopUpNetAdapter(
            base_url="https://topupnet.mock",
            client=client,
        )

        result = adapter.pay(
            biller_code="TOPUPNET",
            account_identifier="01012345678",
            amount=Decimal("50.00"),
            reference="PL-TOPUP-003",
        )

        assert result == PaymentState.UNKNOWN.value
    finally:
        client.close()


def test_topupnet_query_status_waits_for_callback():
    def handler(request: httpx.Request) -> httpx.Response:
        pytest.fail("TopUpNet status must be resolved through its callback.")

    client = httpx.Client(transport=httpx.MockTransport(handler))

    try:
        adapter = TopUpNetAdapter(
            base_url="https://topupnet.mock",
            client=client,
        )

        result = adapter.query_status(
            biller_code="TOPUPNET",
            reference="PL-TOPUP-004",
        )

        assert result == PaymentState.UNKNOWN.value
    finally:
        client.close()


def test_topupnet_rejects_a_different_biller_code():
    client = httpx.Client(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(202, json={"status": "accepted"})
        )
    )

    try:
        adapter = TopUpNetAdapter(
            base_url="https://topupnet.mock",
            client=client,
        )

        with pytest.raises(ValueError, match="unsupported biller"):
            adapter.pay(
                biller_code="AQUACO",
                account_identifier="01012345678",
                amount=Decimal("50.00"),
                reference="PL-TOPUP-005",
            )
    finally:
        client.close()
