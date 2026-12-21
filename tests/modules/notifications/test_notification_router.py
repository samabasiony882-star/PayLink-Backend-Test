"""Router tests. Providers are MOCKS; ``simulated`` must be true in every delivery response."""

import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.modules.notifications import routers
from app.modules.notifications.models import Notification, NotificationChannel
from app.modules.notifications.providers import (
    MockNotificationProvider,
    NotificationProviderRegistry,
)

SMS = NotificationChannel.SMS


@pytest.fixture
def current_user(user):
    return {"id": user.user_id}


@pytest.fixture
def client(session, mocks, current_user):
    app = FastAPI()
    app.include_router(routers.router)
    app.include_router(routers.internal_router)
    app.dependency_overrides[routers.get_db_session] = lambda: session
    app.dependency_overrides[routers.get_current_user_id] = lambda: current_user["id"]
    app.dependency_overrides[routers.require_internal_access] = lambda: None
    app.dependency_overrides[routers.get_provider_registry] = lambda: NotificationProviderRegistry(
        mocks.values()
    )
    return TestClient(app)


@pytest.fixture
def body(user, payment):
    return {
        "user_id": str(user.user_id),
        "payment_id": str(payment.payment_id),
        "channel": "SMS",
        "template_code": "PAYMENT_COMPLETED",
        "payload": {"amount": "102.50"},
    }


def test_unwired_dependencies_fail_closed():
    app = FastAPI()
    app.include_router(routers.router)
    app.include_router(routers.internal_router)
    plain = TestClient(app)
    assert plain.get("/notifications").status_code == 501
    assert plain.post("/internal/notifications", json={}).status_code == 501


@pytest.mark.parametrize("channel", ["SMS", "Email", "Push"])
def test_create_notification(client, body, channel):
    response = client.post("/internal/notifications", json={**body, "channel": channel})
    assert response.status_code == 201
    data = response.json()
    assert data["channel"] == channel and data["status"] == "Pending"
    assert data["retry_count"] == 0 and data["payload"] == {"amount": "102.50"}


def test_create_commits_for_http_callers(client, session, body):
    nid = client.post("/internal/notifications", json=body).json()["notification_id"]
    session.rollback()  # would discard it if the router had not committed
    assert session.get(Notification, uuid.UUID(nid)) is not None


@pytest.mark.parametrize(
    "patch",
    [{"channel": "Telegram"}, {"payload": {}}, {"payload": "text"}, {"template_code": ""}, {"extra": 1}],
)
def test_create_rejects_invalid_input(client, body, patch):
    assert client.post("/internal/notifications", json={**body, **patch}).status_code == 422


def test_create_unknown_user_or_payment_is_404(client, body):
    assert client.post("/internal/notifications", json={**body, "user_id": str(uuid.uuid4())}).status_code == 404
    assert client.post("/internal/notifications", json={**body, "payment_id": str(uuid.uuid4())}).status_code == 404


def test_deliver_reports_simulated_delivery(client, body):
    nid = client.post("/internal/notifications", json=body).json()["notification_id"]
    response = client.post(f"/internal/notifications/{nid}/deliver")
    assert response.status_code == 200
    data = response.json()
    assert data["success"] is True
    assert data["simulated"] is True
    assert data["provider_name"] == "mock-sms"
    assert "SIMULATED" in data["note"]
    assert data["notification"]["status"] == "Delivered"


def test_failed_delivery_and_retry_flow(client, mocks, body):
    mocks[SMS] = MockNotificationProvider(SMS, always_fail=True)
    nid = client.post("/internal/notifications", json=body).json()["notification_id"]

    first = client.post(f"/internal/notifications/{nid}/deliver").json()
    assert first["notification"]["status"] == "Failed" and first["success"] is False

    statuses = []
    for _ in range(3):
        statuses.append(client.post(f"/internal/notifications/{nid}/retry").json()["notification"])
    assert [(s["status"], s["retry_count"]) for s in statuses] == [
        ("Failed", 1), ("Failed", 2), ("Undelivered", 3),
    ]


def test_invalid_transitions_return_409(client, body):
    nid = client.post("/internal/notifications", json=body).json()["notification_id"]
    assert client.post(f"/internal/notifications/{nid}/retry").status_code == 409  # still Pending
    client.post(f"/internal/notifications/{nid}/deliver")
    again = client.post(f"/internal/notifications/{nid}/deliver")
    assert again.status_code == 409
    assert again.json()["detail"]["code"] == "invalid_notification_status_transition"


def test_deliver_unknown_notification_is_404(client):
    assert client.post(f"/internal/notifications/{uuid.uuid4()}/deliver").status_code == 404


def test_missing_provider_is_503(client, mocks, body):
    nid = client.post("/internal/notifications", json=body).json()["notification_id"]
    del mocks[SMS]
    assert client.post(f"/internal/notifications/{nid}/deliver").status_code == 503


def test_history_returns_only_current_users_notifications(client, body, other_user, payment, session):
    client.post("/internal/notifications", json=body)
    client.post("/internal/notifications", json={**body, "channel": "Push"})
    client.post("/internal/notifications", json={**body, "user_id": str(other_user.user_id)})

    data = client.get("/notifications").json()
    assert data["total"] == 2 and len(data["items"]) == 2
    assert {i["user_id"] for i in data["items"]} == {body["user_id"]}

    only_push = client.get("/notifications", params={"channel": "Push"}).json()
    assert only_push["total"] == 1


def test_history_validates_query_params(client):
    assert client.get("/notifications", params={"limit": 0}).status_code == 422
    assert client.get("/notifications", params={"status": "Bogus"}).status_code == 422


def test_get_own_notification_but_not_someone_elses(client, body, other_user, current_user):
    nid = client.post("/internal/notifications", json=body).json()["notification_id"]
    assert client.get(f"/notifications/{nid}").status_code == 200
    current_user["id"] = other_user.user_id
    assert client.get(f"/notifications/{nid}").status_code == 404
