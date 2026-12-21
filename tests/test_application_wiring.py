from app.main import app
from app.modules.notifications.routers import (
    get_current_user_id,
    get_db_session,
    require_internal_access,
)
from app.core.database import get_db


def test_payment_and_notification_routes_are_registered():
    paths = set(app.openapi()["paths"])

    assert "/payments" in paths
    assert "/payments/{payment_id}" in paths
    assert "/notifications" in paths
    assert "/notifications/{notification_id}" in paths
    assert "/internal/notifications" in paths


def test_notifications_dependencies_are_wired_to_existing_application_auth_and_db():
    assert app.dependency_overrides[get_db_session] is get_db
    assert get_current_user_id in app.dependency_overrides
    assert require_internal_access in app.dependency_overrides
