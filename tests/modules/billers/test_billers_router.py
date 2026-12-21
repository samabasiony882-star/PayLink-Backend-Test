from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
import app.main  # Register all application models in Base.metadata

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.core.base import Base
from app.modules.billers import routers
from app.modules.billers.services import BillerManagementService
from app.modules.users.models import UserRole


@pytest.fixture
def engine():
    engine = create_engine(
        "sqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    yield engine
    Base.metadata.drop_all(engine)
    engine.dispose()


@pytest.fixture
def session(engine):
    with Session(engine) as session:
        yield session


@pytest.fixture
def actor():
    return SimpleNamespace(
        user_id=uuid.uuid4(),
        role=UserRole.ADMIN.value,
    )


@pytest.fixture
def client(session, actor):
    test_app = FastAPI()
    test_app.include_router(routers.router)

    def override_get_db():
        yield session

    test_app.dependency_overrides[routers.get_db] = override_get_db
    test_app.dependency_overrides[routers.get_biller_service] = (
        lambda: BillerManagementService(session)
    )
    test_app.dependency_overrides[routers.get_current_user] = (
        lambda: actor
    )

    return TestClient(test_app)


def create_biller(client, code="ELEC_TEST"):
    return client.post(
        "/billers",
        json={
            "name": "Test Electricity Company",
            "code": code,
            "protocol_type": "REST_JSON",
        },
    )


def create_service(client, biller_id):
    return client.post(
        f"/billers/{biller_id}/services",
        json={
            "service_name": "Electricity Bill",
            "category": "Electricity",
            "required_input_fields": {
                "account_number": {
                    "type": "string",
                    "label": "Account Number",
                }
            },
            "min_amount": "1.00",
            "max_amount": "5000.00",
            "supports_live_inquiry": True,
        },
    )


def test_admin_can_create_biller_and_service_and_customer_can_read_catalog(
    client, actor
):
    biller_response = create_biller(client)
    assert biller_response.status_code == 201, biller_response.text

    biller = biller_response.json()
    service_response = create_service(client, biller["biller_id"])
    assert service_response.status_code == 201, service_response.text

    actor.role = "Customer"

    response = client.get("/billers")
    assert response.status_code == 200

    catalog = response.json()
    assert len(catalog) == 1
    assert catalog[0]["code"] == "ELEC_TEST"
    assert catalog[0]["services"][0]["service_name"] == "Electricity Bill"


def test_duplicate_biller_code_returns_409(client):
    first = create_biller(client, "DUPLICATE_TEST")
    assert first.status_code == 201, first.text

    second = create_biller(client, "duplicate_test")
    assert second.status_code == 409


def test_customer_cannot_manage_billers_or_services(client, actor):
    biller_response = create_biller(client)
    assert biller_response.status_code == 201

    biller_id = biller_response.json()["biller_id"]
    service_response = create_service(client, biller_id)
    assert service_response.status_code == 201

    service_id = service_response.json()["service_id"]
    actor.role = "Customer"

    assert create_biller(client, "CUSTOMER_FORBIDDEN").status_code == 403

    assert client.patch(
        f"/billers/{biller_id}",
        json={"name": "Unauthorized Update"},
    ).status_code == 403

    assert client.post(
        f"/billers/{biller_id}/services",
        json={
            "service_name": "Unauthorized Service",
            "category": "Electricity",
            "required_input_fields": {"account_number": {"type": "string"}},
            "min_amount": "1.00",
            "max_amount": "1000.00",
            "supports_live_inquiry": False,
        },
    ).status_code == 403

    assert client.patch(
        f"/billers/services/{service_id}",
        json={"is_active": False},
    ).status_code == 403


def test_unknown_biller_returns_404(client):
    unknown_id = uuid.uuid4()

    assert client.get(f"/billers/{unknown_id}").status_code == 404
    assert client.get(
        f"/billers/{unknown_id}/services"
    ).status_code == 404


def test_inactive_service_is_hidden_from_customer_catalog(client, actor):
    biller_response = create_biller(client)
    assert biller_response.status_code == 201

    biller_id = biller_response.json()["biller_id"]
    service_response = create_service(client, biller_id)
    assert service_response.status_code == 201

    service_id = service_response.json()["service_id"]

    update_response = client.patch(
        f"/billers/services/{service_id}",
        json={"is_active": False},
    )
    assert update_response.status_code == 200, update_response.text

    actor.role = "Customer"
    catalog_response = client.get("/billers")

    assert catalog_response.status_code == 200
    assert len(catalog_response.json()) == 1
    assert catalog_response.json()[0]["services"] == []


def test_invalid_service_amount_range_returns_422(client):
    biller_response = create_biller(client)
    assert biller_response.status_code == 201

    biller_id = biller_response.json()["biller_id"]
    service_response = create_service(client, biller_id)
    assert service_response.status_code == 201

    service_id = service_response.json()["service_id"]

    response = client.patch(
        f"/billers/services/{service_id}",
        json={"min_amount": "6000.00"},
    )

    assert response.status_code == 422


def test_invalid_biller_payload_returns_422(client):
    response = client.post(
        "/billers",
        json={
            "name": "Invalid Company",
            "code": "INVALID_TEST",
            "protocol_type": "INVALID_PROTOCOL",
        },
    )

    assert response.status_code == 422


def test_unauthenticated_user_cannot_read_catalog(client):
    client.app.dependency_overrides.pop(routers.get_current_user)

    response = client.get("/billers")

    assert response.status_code == 401
