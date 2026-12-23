"""Billers تجريبية + mock servers.
   python demo_billers.py                 يضيف البيانات ويشغّل الـ mocks (سيبيه شغال)
   python demo_billers.py callback PL-..  يبعت رد TopUpNet بـ success
"""
import hashlib, hmac, json, os, sys, time, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

os.environ.setdefault("DATABASE_URL", "postgresql+psycopg://paylink_user:paylink_local_password@localhost:5433/paylink_db")

if sys.argv[1:2] == ["callback"]:
    body = json.dumps({"clientReference": sys.argv[2], "status": "success"}).encode()
    sig = "sha256=" + hmac.new(b"cb", body, hashlib.sha256).hexdigest()
    req = urllib.request.Request("http://127.0.0.1:8000/payments/callbacks/topupnet", data=body,
                                 headers={"X-TopUpNet-Signature": sig, "Content-Type": "application/json"})
    print(urllib.request.urlopen(req).read().decode())
    sys.exit()

from sqlalchemy import select
import app.main  # noqa: F401  (registers all models)
from app.core.database import SessionLocal
from app.modules.billers.models import Biller, BillerService

with SessionLocal() as db:
    for code, protocol, category in [("ELECTROCO", "REST_JSON", "Electricity"),
                                     ("AQUACO", "SOAP_XML", "Water"),
                                     ("TOPUPNET", "ASYNC_REST", "Mobile")]:
        biller = db.scalar(select(Biller).where(Biller.code == code))
        if biller is None:
            biller = Biller(name=code, code=code, protocol_type=protocol)
            db.add(biller); db.flush()
        service = db.scalar(select(BillerService).where(BillerService.biller_id == biller.biller_id))
        if service is None:
            service = BillerService(biller_id=biller.biller_id, service_name=category, category=category,
                                    required_input_fields={"account": "string"}, min_amount=5,
                                    max_amount=10000, supports_live_inquiry=False)
            db.add(service); db.flush()
        print(f"{code:10} service_id = {service.service_id}")
    db.commit()

class Mock(BaseHTTPRequestHandler):
    def do_POST(self):
        request = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode()
        if self.path == "/api/v2/payments":
            if "SLOW" in request:
                time.sleep(12)
            body = '{"status":"paid"}'
        elif self.path == "/soap/billing":
            code = "E01" if "FAIL" in request else "00"
            body = f"<r><ResultCode>{code}</ResultCode><ResultMessage>Invalid account</ResultMessage></r>"
        else:
            body = '{"status":"accepted"}'
        try:
            self.send_response(200); self.end_headers(); self.wfile.write(body.encode())
        except OSError:
            pass

print("\nMock billers شغالين على port 8101 ... سيبي الـ terminal ده مفتوح")
ThreadingHTTPServer(("127.0.0.1", 8101), Mock).serve_forever()
