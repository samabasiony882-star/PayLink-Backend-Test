
"""Real SMS and Push providers for PayLink."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from app.modules.notifications.models import NotificationChannel
from app.modules.notifications.providers import (
    DeliveryResult,
    NotificationMessage,
)

logger = logging.getLogger(__name__)

E164_PATTERN = re.compile(r"^\+[1-9]\d{7,14}$")


def _format_amount(payload: dict[str, Any]) -> str:
    value = payload.get("total_amount", payload.get("amount", ""))
    return str(value)


def _notification_text(message: NotificationMessage) -> tuple[str, str]:
    payload = message.payload
    reference = str(payload.get("reference_number", ""))
    amount = _format_amount(payload)
    reason = str(payload.get("reason", ""))

    templates = {
        "PAYMENT_COMPLETED": (
            "Payment completed",
            f"Your PayLink payment {reference} was completed. "
            f"Total: {amount} EGP.",
        ),
        "PAYMENT_FAILED": (
            "Payment failed",
            f"Your PayLink payment {reference} failed. {reason}",
        ),
        "PAYMENT_PROCESSING": (
            "Payment processing",
            f"Your PayLink payment {reference} is being processed.",
        ),
    }

    return templates.get(
        message.template_code,
        (
            "PayLink notification",
            f"Payment update: {reference}.",
        ),
    )


class TwilioSMSProvider:
    channel = NotificationChannel.SMS
    provider_name = "twilio"
    is_mock = False

    def __init__(
        self,
        *,
        account_sid: str,
        auth_token: str,
        from_number: str | None = None,
        messaging_service_sid: str | None = None,
        timeout: float = 15.0,
        post: Callable[..., Any] | None = None,
    ) -> None:
        if not account_sid or not auth_token:
            raise ValueError("Twilio Account SID and Auth Token are required.")

        if bool(from_number) == bool(messaging_service_sid):
            raise ValueError(
                "Configure exactly one of TWILIO_FROM_NUMBER "
                "or TWILIO_MESSAGING_SERVICE_SID."
            )

        self._account_sid = account_sid
        self._auth_token = auth_token
        self._from_number = from_number
        self._messaging_service_sid = messaging_service_sid
        self._timeout = timeout
        self._post = post or httpx.post

    def send(self, message: NotificationMessage) -> DeliveryResult:
        recipient = message.recipient_phone_number

        if not recipient or not E164_PATTERN.fullmatch(recipient):
            return DeliveryResult(
                success=False,
                provider_name=self.provider_name,
                simulated=False,
                error="Recipient phone number must be in E.164 format.",
            )

        _, body = _notification_text(message)

        form_data: dict[str, str] = {
            "To": recipient,
            "Body": body,
        }

        if self._messaging_service_sid:
            form_data["MessagingServiceSid"] = self._messaging_service_sid
        else:
            form_data["From"] = self._from_number or ""

        url = (
            "https://api.twilio.com/2010-04-01/"
            f"Accounts/{self._account_sid}/Messages.json"
        )

        try:
            response = self._post(
                url,
                data=form_data,
                auth=(self._account_sid, self._auth_token),
                timeout=self._timeout,
            )
            response.raise_for_status()
            response_data = response.json()

            return DeliveryResult(
                success=True,
                provider_name=self.provider_name,
                simulated=False,
                provider_message_id=response_data.get("sid"),
            )

        except httpx.HTTPStatusError as exc:
            logger.warning(
                "Twilio rejected notification %s with HTTP %s",
                message.notification_id,
                exc.response.status_code,
            )
            return DeliveryResult(
                success=False,
                provider_name=self.provider_name,
                simulated=False,
                error=f"Twilio returned HTTP {exc.response.status_code}.",
            )

        except httpx.RequestError as exc:
            logger.warning(
                "Twilio request failed for notification %s: %s",
                message.notification_id,
                type(exc).__name__,
            )
            return DeliveryResult(
                success=False,
                provider_name=self.provider_name,
                simulated=False,
                error=f"Twilio network error: {type(exc).__name__}.",
            )

        except (ValueError, KeyError, TypeError):
            logger.exception(
                "Invalid Twilio response for notification %s",
                message.notification_id,
            )
            return DeliveryResult(
                success=False,
                provider_name=self.provider_name,
                simulated=False,
                error="Invalid response from Twilio.",
            )


class FirebasePushProvider:
    channel = NotificationChannel.PUSH
    provider_name = "firebase-fcm"
    is_mock = False

    def __init__(
        self,
        *,
        service_account_file: str,
        project_id: str | None = None,
        app_name: str = "paylink",
    ) -> None:
        credential_path = Path(service_account_file)

        if not credential_path.is_file():
            raise ValueError(
                "Firebase service account file does not exist."
            )

        import firebase_admin
        from firebase_admin import credentials, messaging

        self._messaging = messaging

        try:
            self._app = firebase_admin.get_app(app_name)
        except ValueError:
            options = {}
            if project_id:
                options["projectId"] = project_id

            credential = credentials.Certificate(str(credential_path))
            self._app = firebase_admin.initialize_app(
                credential,
                options=options,
                name=app_name,
            )

    @staticmethod
    def _data_payload(message: NotificationMessage) -> dict[str, str]:
        data = {
            "notification_id": str(message.notification_id),
            "payment_id": str(message.payment_id),
            "template_code": message.template_code,
        }

        for key, value in message.payload.items():
            if isinstance(value, str):
                data[str(key)] = value
            elif value is None:
                data[str(key)] = ""
            else:
                data[str(key)] = json.dumps(
                    value,
                    ensure_ascii=False,
                    separators=(",", ":"),
                )

        return data

    def send(self, message: NotificationMessage) -> DeliveryResult:
        fids = message.firebase_installation_ids

        if not fids:
            return DeliveryResult(
                success=False,
                provider_name=self.provider_name,
                simulated=False,
                error="No active Firebase installations are registered.",
            )

        title, body = _notification_text(message)
        data = self._data_payload(message)

        messages = [
            self._messaging.Message(
                fid=fid,
                notification=self._messaging.Notification(
                    title=title,
                    body=body,
                ),
                data=data,
            )
            for fid in fids
        ]

        success_count = 0
        message_ids: list[str] = []
        invalid_fids: list[str] = []
        failure_count = 0

        try:
            # Firebase Admin SDK supports up to 500 messages per batch.
            for start in range(0, len(messages), 500):
                batch = messages[start : start + 500]
                batch_fids = fids[start : start + 500]

                response = self._messaging.send_each(
                    batch,
                    app=self._app,
                )

                success_count += response.success_count
                failure_count += response.failure_count

                for fid, item in zip(
                    batch_fids,
                    response.responses,
                    strict=True,
                ):
                    if item.success:
                        if item.message_id:
                            message_ids.append(item.message_id)
                    elif isinstance(
                        item.exception,
                        self._messaging.UnregisteredError,
                    ):
                        invalid_fids.append(fid)

            return DeliveryResult(
                success=success_count > 0,
                provider_name=self.provider_name,
                simulated=False,
                provider_message_id=(
                    message_ids[0] if message_ids else None
                ),
                error=(
                    None
                    if success_count > 0
                    else f"Firebase delivery failed for {failure_count} device(s)."
                ),
                invalid_fids=tuple(invalid_fids),
            )

        except Exception as exc:
            logger.exception(
                "Firebase delivery failed for notification %s",
                message.notification_id,
            )
            return DeliveryResult(
                success=False,
                provider_name=self.provider_name,
                simulated=False,
                error=f"Firebase error: {type(exc).__name__}.",
            )
