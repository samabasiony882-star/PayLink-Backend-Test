"""Mock billers. MOCK_BILLER = electroco | aquaco | topupnet.

MOCK_MODE = success | fail | slow (slow answers after 12s, past the timeout).
"""
import hashlib
import hmac
import json
import os
import threading
import time
import urllib.request
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BILLER = os.getenv("MOCK_BILLER", "electroco")
MODE = os.getenv("MOCK_MODE", "success")
PORT = int(os.getenv("MOCK_PORT", "8101"))
CALLBACK_DELAY = float(os.getenv("MOCK_CALLBACK_DELAY_SECONDS", "5"))
ELECTROCO_SECRET = os.getenv("PAYLINK_ELECTROCO_API_SECRET", "local-electroco-secret")
TOPUPNET_SECRET = os.getenv("PAYLINK_TOPUPNET_CALLBACK_SECRET", "local-topupnet-secret")
PAYMENTS: dict[str, str] = {}  # reference -> success | failed


def sign(secret: str, message: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def send_callback(url: str, reference: str) -> None:
    time.sleep(CALLBACK_DELAY)
    body = json.dumps(
        {"clientReference": reference, "status": PAYMENTS[reference]}
    ).encode()
    request = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "X-TopUpNet-Signature": sign(TOPUPNET_SECRET, body),
        },
    )
    try:
        urllib.request.urlopen(request, timeout=10)
    except Exception as exc:  # the mock only logs delivery problems
        print(f"Callback failed: {exc}", flush=True)


class Handler(BaseHTTPRequestHandler):
    def _reply(self, body: bytes, content_type: str = "application/json", code: int = 200):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, data: dict, code: int = 200):
        self._reply(json.dumps(data).encode(), code=code)

    def _result(self, reference: str) -> str:
        PAYMENTS.setdefault(reference, "failed" if MODE == "fail" else "success")
        if MODE == "slow":
            time.sleep(12)
        return PAYMENTS[reference]

    def _signed(self, body: bytes) -> bool:
        message = f"{self.command}\n{self.path}\n".encode() + body
        return hmac.compare_digest(
            self.headers.get("X-ElectroCo-Signature", ""),
            sign(ELECTROCO_SECRET, message),
        )

    def do_GET(self):
        if self.path == "/health":
            return self._json({"status": "ok"})
        if BILLER != "electroco" or not self._signed(b""):
            return self._json({"error": "unauthorized"}, 401)
        reference = self.path.rsplit("/", 1)[-1]
        self._json({"status": PAYMENTS.get(reference, "not_found")})

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))

        if BILLER == "electroco":
            if not self._signed(body):
                return self._json({"error": "bad signature"}, 401)
            return self._json(
                {"status": self._result(json.loads(body)["paymentReference"])}
            )

        if BILLER == "aquaco":
            fields = {e.tag.rsplit("}", 1)[-1]: e.text for e in ET.fromstring(body).iter()}
            reference = fields["clientReference"]
            if "SubmitWaterPayment" in fields:
                result = self._result(reference)
            else:
                result = PAYMENTS.get(reference)
            code = {"success": "00", "failed": "REJECTED"}.get(result, "PENDING")
            xml = (
                f"<Response><ResultCode>{code}</ResultCode>"
                f"<ResultMessage>{code}</ResultMessage></Response>"
            )
            return self._reply(xml.encode(), "text/xml")

        data = json.loads(body)
        reference = data["clientReference"]
        PAYMENTS.setdefault(reference, "failed" if MODE == "fail" else "success")
        url = data.get("callbackUrl")
        if url and MODE != "slow":
            threading.Thread(
                target=send_callback, args=(url, reference), daemon=True
            ).start()
        elif MODE == "slow":
            time.sleep(12)
        self._json({"status": "accepted"}, 202)


if __name__ == "__main__":
    print(f"Mock {BILLER} on port {PORT}, mode={MODE}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
