"""PayLink FastAPI application entry point and cross-module dependency wiring."""
from __future__ import annotations

from uuid import UUID

from fastapi import Depends, FastAPI, HTTPException, status
from app.modules.billers.routers import router as billers_router
from app.modules.wallets.routers import router as wallets_router
from app.core.database import get_db
from app.modules.notifications.routers import (
    get_current_user_id as _notifications_get_current_user_id,
    get_db_session as _notifications_get_db_session,
    internal_router as notifications_internal_router,
    require_internal_access as _notifications_require_internal_access,
    router as notifications_router,
)
from app.modules.payments.routers import router as payments_router
from app.modules.payments.refunds_router import router as refunds_router
from app.modules.users.models import User, UserRole
from app.modules.users.routers import get_current_user, router as users_router

app = FastAPI(title="PayLink API", version="1.0.0")

# Existing user authentication is the single source of truth for both Payments
# and the customer-facing Notifications history endpoints.
def _notifications_current_user_id(
    current_user: User = Depends(get_current_user),
) -> UUID:
    return current_user.user_id


# Internal notification creation/delivery is restricted to privileged users.
# It is not exposed as an unauthenticated public endpoint.
def _notifications_internal_access(
    current_user: User = Depends(get_current_user),
) -> None:
    if current_user.role not in (UserRole.ADMIN.value, UserRole.SUPPORT.value):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin or Support role is required for internal notification operations.",
        )


app.dependency_overrides[_notifications_get_db_session] = get_db
app.dependency_overrides[_notifications_get_current_user_id] = _notifications_current_user_id
app.dependency_overrides[_notifications_require_internal_access] = _notifications_internal_access

app.include_router(users_router)
app.include_router(wallets_router)
app.include_router(payments_router)
app.include_router(refunds_router)
app.include_router(billers_router)
app.include_router(notifications_router)
app.include_router(notifications_internal_router)


@app.get("/health", tags=["system"])
def health() -> dict[str, str]:
    return {"status": "ok"}
