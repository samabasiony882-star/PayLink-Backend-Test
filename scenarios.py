"""تجربة السيناريوهات 1-8 من البريف (قسم 2.7) على داتابيز منفصلة.  التشغيل: python scenarios.py"""
import hashlib, hmac, json, logging, os, subprocess, sys, threading, time, uuid
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = "postgresql+psycopg://paylink_user:paylink_local_password@localhost:5433"
BASE = os.getenv("SCENARIO_DB_SERVER", BASE)
DB = "paylink_scenarios"
MODE = {"electro_delay": 0.0, "aqua_code": "00"}

# ---------- mock billers ----------
class Mock(BaseHTTPRequestHandler):
    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        if self.path == "/api/v2/payments":            # ElectroCo
            time.sleep(MODE["electro_delay"]); body = b'{"status":"paid"}'
        elif self.path == "/soap/billing":             # AquaCo
            body = f"<r><ResultCode>{MODE['aqua_code']}</ResultCode><ResultMessage>Invalid account</ResultMessage></r>".encode()
        else:                                          # TopUpNet
            body = b'{"status":"accepted"}'
        try:
            self.send_response(200); self.end_headers(); self.wfile.write(body)
        except OSError:
            pass
    def log_message(self, *a): pass

server = ThreadingHTTPServer(("127.0.0.1", 0), Mock)
threading.Thread(target=server.serve_forever, daemon=True).start()
url = f"http://127.0.0.1:{server.server_port}"

os.environ.update(DATABASE_URL=f"{BASE}/{DB}", JWT_SECRET_KEY="scenario-secret-key-at-least-32-characters",
    PAYLINK_ELECTROCO_BASE_URL=url, PAYLINK_ELECTROCO_API_SECRET="s", PAYLINK_AQUACO_BASE_URL=url,
    PAYLINK_TOPUPNET_BASE_URL=url, PAYLINK_TOPUPNET_CALLBACK_SECRET="cb",
    PAYLINK_SMS_PROVIDER="mock", PAYLINK_PUSH_PROVIDER="mock")

# ---------- fresh database ----------
from sqlalchemy import create_engine, text, select
admin = create_engine(f"{BASE}/postgres", isolation_level="AUTOCOMMIT")
with admin.connect() as c:
    c.execute(text(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE)"))
    c.execute(text(f"CREATE DATABASE {DB}"))
subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], check=True, capture_output=True)

from fastapi.testclient import TestClient
from app.main import app
from app.core.database import SessionLocal
from app.core.security import create_access_token
from app.modules.billers.models import Biller, BillerService
from app.modules.users.models import User
from app.modules.wallets.services import WalletService, LedgerService
from app.modules.notifications.models import Notification, NotificationChannel
from app.modules.notifications.providers import MockNotificationProvider, NotificationProviderRegistry
from app.modules.notifications.services import NotificationService
import app.integrations.payment_notifications as pn
logging.disable(logging.CRITICAL)
client = TestClient(app)

def new_user(role="Customer", money=None):
    with SessionLocal() as db:
        n = uuid.uuid4().int % 10**8
        u = User(full_name="t", email=f"{n}@t.com", phone_number=f"010{n:08d}", password_hash="x", role=role)
        db.add(u); db.flush()
        if money is not None:
            w = WalletService(db).create_wallet(u.user_id)
            LedgerService(db).top_up(w.wallet_id, Decimal(money))
        db.commit()
        return u.user_id, {"Authorization": f"Bearer {create_access_token(u.user_id)[0]}"}

def new_service(code, protocol, category):
    with SessionLocal() as db:
        b = Biller(name=code, code=code, protocol_type=protocol); db.add(b); db.flush()
        s = BillerService(biller_id=b.biller_id, service_name=code, category=category,
            required_input_fields={"account": "string"}, min_amount=5, max_amount=10000, supports_live_inquiry=False)
        db.add(s); db.commit()
        return str(s.service_id)

def pay(headers, service, amount="100.00", key=None):
    return client.post("/payments", headers=headers, json={"service_id": service, "account_identifier": "12345",
        "bill_amount": amount, "idempotency_key": key or str(uuid.uuid4())})

def balances(user):
    with SessionLocal() as db:
        b = WalletService(db).get_balances_by_user_id(user)
        return b.available_balance, b.held_balance

def check(number, title, ok, details):
    print(f"{'PASS' if ok else 'FAIL'}  {number}. {title}\n      {details}")

electro = new_service("ELECTROCO", "REST_JSON", "Electricity")
aqua = new_service("AQUACO", "SOAP_XML", "Water")
topup = new_service("TOPUPNET", "ASYNC_REST", "Mobile")
support_id, support = new_user("Support")

# 1
u, h = new_user(money="1000"); a = pay(h, electro, key="same").json(); b = pay(h, electro, key="same").json()
check(1, "Same request twice", a["payment_id"] == b["payment_id"] and balances(u) == (Decimal("897.50"), 0),
      f"state={a['current_state']} balances={balances(u)}")
# 2
u, h = new_user(money="1000"); MODE["electro_delay"] = 12
p = pay(h, electro).json(); MODE["electro_delay"] = 0
check(2, "ElectroCo takes 12s", p["current_state"] == "Unknown" and balances(u)[1] == Decimal("102.50"),
      f"state={p['current_state']} (available, held)={balances(u)}")
# 3
u, h = new_user(money="1000"); MODE["aqua_code"] = "E01"; p = pay(h, aqua).json(); MODE["aqua_code"] = "00"
with SessionLocal() as db:
    sms = db.scalar(select(Notification).where(Notification.user_id == u, Notification.channel == "SMS"))
check(3, "AquaCo error code", p["current_state"] == "Failed" and balances(u) == (1000, 0) and sms is not None and "E01" in sms.payload,
      f"state={p['current_state']} balances={balances(u)} sms_has_reason={sms is not None and 'E01' in sms.payload}")
# 4
u, h = new_user(money="110"); out = []
threads = [threading.Thread(target=lambda: out.append(pay(h, electro).json())) for _ in range(2)]
[t.start() for t in threads]; [t.join() for t in threads]
states = sorted(x.get("current_state", str(x)) for x in out)
check(4, "Two payments at once", states == ["Completed", "Rejected"] and balances(u)[0] >= 0, f"states={states} balances={balances(u)}")
# 5
original = pn.build_configured_provider_registry
def broken():
    return NotificationProviderRegistry(MockNotificationProvider(c, always_fail=c == NotificationChannel.SMS) for c in NotificationChannel)
pn.build_configured_provider_registry = broken
u, h = new_user(money="1000"); p = pay(h, electro).json(); pn.build_configured_provider_registry = original
with SessionLocal() as db:
    n = db.scalar(select(Notification).where(Notification.user_id == u, Notification.channel == "SMS"))
    service = NotificationService(db, broken())
    while n.status == "Failed":
        service.retry(n.notification_id)
    db.commit()
    check(5, "SMS provider down", p["current_state"] == "Completed" and n.status == "Undelivered" and n.retry_count == 3,
          f"payment={p['current_state']} sms={n.status} retries={n.retry_count}")
# 6
u, h = new_user(money="1000"); p = pay(h, topup).json()
body = json.dumps({"clientReference": p["reference_number"], "status": "success"}).encode()
sig = {"X-TopUpNet-Signature": "sha256=" + hmac.new(b"cb", body, hashlib.sha256).hexdigest()}
first = client.post("/payments/callbacks/topupnet", content=body, headers=sig).json()
second = client.post("/payments/callbacks/topupnet", content=body, headers=sig).json()
check(6, "Duplicate TopUpNet callback", first["status"] == "processed" and second["status"] == "ignored" and balances(u) == (Decimal("898.50"), 0),
      f"first={first['status']} second={second['status']} balances={balances(u)}")
# 7
u, h = new_user(money="1000"); MODE["aqua_code"] = "E01"; p = pay(h, aqua).json(); MODE["aqua_code"] = "00"
report = client.post("/payments/reconciliation/settlement", headers=support,
    content=f"reference_number,status,amount\n{p['reference_number']},paid,100.00\n".encode()).json()
check(7, "Settlement lists a Failed payment", [d["reason"] for d in report["discrepancies"]] == ["status_mismatch"], f"report={report}")
# 8: a new biller needs only a new adapter + configuration; payment modules stay unchanged
from app.integrations.biller_adapter import BillerAdapterRegistry, MockBillerAdapter
from app.modules.payments.routers import get_biller_adapter
app.dependency_overrides[get_biller_adapter] = lambda: BillerAdapterRegistry({"GASCO": MockBillerAdapter("Completed")})
gas = new_service("GASCO", "REST_JSON", "Electricity")
u, h = new_user(money="1000"); p = pay(h, gas).json(); del app.dependency_overrides[get_biller_adapter]
check(8, "Add a new biller", p.get("current_state") == "Completed" and balances(u) == (Decimal("897.50"), 0),
      f"state={p.get('current_state')} balances={balances(u)}")
server.shutdown()
