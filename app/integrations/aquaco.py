"""AquaCo SOAP/XML biller integration."""

from __future__ import annotations

import logging
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable
from decimal import Decimal

import httpx

from app.modules.payments.models import PaymentState

logger = logging.getLogger(__name__)

SOAP_NAMESPACE = "http://schemas.xmlsoap.org/soap/envelope/"
AQUA_NAMESPACE = "urn:aquaco:billing:v1"

SUCCESS_CODES = {"00", "SUCCESS", "PAID"}
PENDING_CODES = {"PENDING", "PROCESSING", "ACCEPTED"}


class AquaCoSOAPAdapter:
    """Adapter for AquaCo's SOAP-style XML API."""

    ENDPOINT = "/soap/billing"

    def __init__(
        self,
        *,
        base_url: str,
        client: httpx.Client | None = None,
        sleeper: Callable[[float], None] | None = None,
        response_delay_seconds: float = 2.5,
    ) -> None:
        if not base_url.strip():
            raise ValueError("AquaCo base_url is required.")

        if not 2.0 <= response_delay_seconds <= 4.0:
            raise ValueError(
                "AquaCo response delay must be between 2 and 4 seconds."
            )

        self.base_url = base_url.rstrip("/")
        self.client = client or httpx.Client()
        self.sleeper = sleeper or time.sleep
        self.response_delay_seconds = response_delay_seconds
        self.last_error_code: str | None = None
        self.last_error_message: str | None = None

    @staticmethod
    def _validate_biller_code(biller_code: str) -> None:
        if biller_code.strip().upper() != "AQUACO":
            raise ValueError("AquaCo adapter received an unsupported biller.")

    @staticmethod
    def _format_amount(amount: Decimal) -> str:
        amount = Decimal(amount)

        if not amount.is_finite() or amount <= 0:
            raise ValueError("AquaCo amount must be a positive finite Decimal.")

        return format(amount, ".2f")

    @staticmethod
    def _build_soap_envelope(
        operation: str,
        fields: dict[str, str],
    ) -> bytes:
        ET.register_namespace("soap", SOAP_NAMESPACE)
        ET.register_namespace("aqua", AQUA_NAMESPACE)

        envelope = ET.Element(f"{{{SOAP_NAMESPACE}}}Envelope")
        body = ET.SubElement(envelope, f"{{{SOAP_NAMESPACE}}}Body")
        operation_element = ET.SubElement(
            body,
            f"{{{AQUA_NAMESPACE}}}{operation}",
        )

        for field_name, value in fields.items():
            field = ET.SubElement(
                operation_element,
                f"{{{AQUA_NAMESPACE}}}{field_name}",
            )
            field.text = value

        return ET.tostring(
            envelope,
            encoding="utf-8",
            xml_declaration=True,
        )

    @staticmethod
    def _local_name(tag: str) -> str:
        return tag.rsplit("}", 1)[-1]

    def _parse_result(self, response_body: bytes) -> str:
        self.last_error_code = None
        self.last_error_message = None

        try:
            root = ET.fromstring(response_body)
        except ET.ParseError:
            logger.warning("AquaCo returned malformed SOAP XML.")
            return PaymentState.UNKNOWN.value

        for element in root.iter():
            name = self._local_name(element.tag)
            value = (element.text or "").strip()

            if name == "ResultCode":
                self.last_error_code = value.upper()
            elif name == "ResultMessage":
                self.last_error_message = value

        result_code = self.last_error_code

        if not result_code:
            logger.warning("AquaCo SOAP response has no ResultCode.")
            return PaymentState.UNKNOWN.value

        if result_code in SUCCESS_CODES:
            return PaymentState.COMPLETED.value

        if result_code in PENDING_CODES:
            return PaymentState.UNKNOWN.value

        logger.warning("AquaCo rejected payment with code: %s", result_code)
        return PaymentState.FAILED.value

    def _send_soap(
        self,
        *,
        operation: str,
        soap_action: str,
        fields: dict[str, str],
        timeout_seconds: float,
    ) -> str:
        body = self._build_soap_envelope(operation, fields)

        try:
            # Simulate AquaCo's documented 2–4 second response latency.
            self.sleeper(self.response_delay_seconds)

            response = self.client.post(
                f"{self.base_url}{self.ENDPOINT}",
                content=body,
                headers={
                    "Content-Type": "text/xml; charset=utf-8",
                    "Accept": "text/xml",
                    "SOAPAction": soap_action,
                },
                timeout=timeout_seconds,
            )

            if not 200 <= response.status_code < 300:
                logger.warning(
                    "AquaCo returned HTTP status %s.",
                    response.status_code,
                )
                return PaymentState.UNKNOWN.value

            return self._parse_result(response.content)

        except (httpx.HTTPError, ET.ParseError, ValueError):
            # A transport failure does not prove whether AquaCo processed
            # the payment. Keep the wallet hold until status is confirmed.
            logger.exception("AquaCo request failed ambiguously.")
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

        fields = {
            "accountNumber": account_identifier,
            "paymentAmount": self._format_amount(amount),
            "clientReference": reference,
        }

        return self._send_soap(
            operation="SubmitWaterPayment",
            soap_action="SubmitWaterPayment",
            fields=fields,
            timeout_seconds=timeout_seconds,
        )

    def query_status(
        self,
        *,
        biller_code: str,
        reference: str,
        timeout_seconds: float = 10.0,
    ) -> str:
        self._validate_biller_code(biller_code)

        fields = {
            "clientReference": reference,
        }

        return self._send_soap(
            operation="GetPaymentStatus",
            soap_action="GetPaymentStatus",
            fields=fields,
            timeout_seconds=timeout_seconds,
        )

    def close(self) -> None:
        self.client.close()
