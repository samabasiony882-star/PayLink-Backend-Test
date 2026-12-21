
from uuid import UUID, uuid4

import pytest
import app.main  # noqa: F401 - register all project models

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.core.base import Base
from app.modules.users import routers
from app.modules.users.models import (
    AccountStatus,
    DevicePlatform,
    User,
    UserDevice,
    UserRole,
    VerificationLevel,
)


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
    with Session(engine, expire_on_commit=False) as db:
        yield db


def make_user(session):
    suffix = uuid4().hex
    user = User(
        full_name="Device Test User",
        email=f"{suffix}@example.test",
        phone_number=f"+201{uuid4().int % 10**9:09d}",
        password_hash="test-hash",
        role=UserRole.CUSTOMER.value,
        verification_level=VerificationLevel.BASIC.value,
        account_status=AccountStatus.ACTIVE.value,
    )
    session.add(user)
    session.flush()
    return user


@pytest.fixture
def scenario(session):
    return {
        "first": make_user(session),
        "second": make_user(session),
    }


@pytest.fixture
def actor_box(scenario):
    return {"user": scenario["first"]}


@pytest.fixture
def client(session, actor_box):
    app = FastAPI()
    app.include_router(routers.router)

    app.dependency_overrides[routers.get_db] = lambda: session
    app.dependency_overrides[routers.get_current_user] = (
        lambda: actor_box["user"]
    )

    return TestClient(app)


def register(client, fid="test-firebase-installation", platform="android"):
    return client.post(
        "/users/me/devices",
        json={
            "firebase_installation_id": fid,
            "platform": platform,
        },
    )


def test_register_device(client, session, actor_box):
    response = register(client)

    assert response.status_code == 201, response.text
    data = response.json()

    assert data["platform"] == "android"
    assert data["is_active"] is True

    device = session.get(UserDevice, UUID(data["device_id"]))
    assert device is not None
    assert device.user_id == actor_box["user"].user_id


def test_register_same_device_updates_existing_record(
    client, session
):
    first = register(client)
    second = register(client, platform="ios")

    assert first.status_code == 201
    assert second.status_code == 201

    assert first.json()["device_id"] == second.json()["device_id"]

    devices = session.scalars(select(UserDevice)).all()
    assert len(devices) == 1
    assert devices[0].platform == DevicePlatform.IOS.value
    assert devices[0].is_active is True


def test_device_is_reassigned_when_another_user_registers_it(
    client, session, actor_box, scenario
):
    first = register(client)
    device_id = first.json()["device_id"]

    actor_box["user"] = scenario["second"]
    second = register(client)

    assert second.status_code == 201
    assert second.json()["device_id"] == device_id

    device = session.get(UserDevice, UUID(device_id))
    assert device.user_id == scenario["second"].user_id

    assert client.get("/users/me/devices").json()[0]["device_id"] == device_id


def test_list_returns_only_current_users_active_devices(
    client, session, actor_box, scenario
):
    own_active = UserDevice(
        user_id=scenario["first"].user_id,
        firebase_installation_id="own-active",
        platform="android",
        is_active=True,
    )
    own_inactive = UserDevice(
        user_id=scenario["first"].user_id,
        firebase_installation_id="own-inactive",
        platform="ios",
        is_active=False,
    )
    other_active = UserDevice(
        user_id=scenario["second"].user_id,
        firebase_installation_id="other-active",
        platform="web",
        is_active=True,
    )

    session.add_all([own_active, own_inactive, other_active])
    session.commit()

    response = client.get("/users/me/devices")

    assert response.status_code == 200
    data = response.json()

    assert len(data) == 1
    assert data[0]["device_id"] == str(own_active.device_id)


def test_revoke_own_device(client, session):
    response = register(client)
    device_id = response.json()["device_id"]

    revoked = client.delete(f"/users/me/devices/{device_id}")

    assert revoked.status_code == 204

    device = session.get(UserDevice, UUID(device_id))
    assert device.is_active is False

    assert client.get("/users/me/devices").json() == []


def test_user_cannot_revoke_another_users_device(
    client, session, actor_box, scenario
):
    response = register(client)
    device_id = response.json()["device_id"]

    actor_box["user"] = scenario["second"]

    revoked = client.delete(f"/users/me/devices/{device_id}")

    assert revoked.status_code == 404

    device = session.get(UserDevice, UUID(device_id))
    assert device.is_active is True


@pytest.mark.parametrize(
    "payload",
    [
        {"firebase_installation_id": "", "platform": "android"},
        {"firebase_installation_id": "valid-fid", "platform": "windows"},
        {"firebase_installation_id": "   ", "platform": "ios"},
    ],
)
def test_register_rejects_invalid_payload(client, payload):
    response = client.post("/users/me/devices", json=payload)
    assert response.status_code == 422


def test_device_routes_require_authentication():
    app = FastAPI()
    app.include_router(routers.router)
    client = TestClient(app)

    response = client.get("/users/me/devices")

    assert response.status_code == 401
