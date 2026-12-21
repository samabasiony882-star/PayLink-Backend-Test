
"""HTTP layer for the Notifications module.

User-facing routes:
    - Read notification history for the authenticated user.

Internal routes:
    - Create, deliver and retry notifications.
    - Protected by internal access control.

Database sessions, authentication and role authorization are wired
through app.main using FastAPI dependency overrides.
"""

from __future__ import annotations

import functools
import uuid

from collections.abc import Callable
from typing import Annotated, TypeVar

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.modules.notifications.exceptions import (
    InvalidNotificationChannelError,
    InvalidNotificationPayloadError,
    InvalidNotificationQueryError,
    InvalidNotificationStatusTransitionError,
    NotificationError,
    NotificationNotFoundError,
    NotificationPaymentNotFoundError,
    NotificationProviderNotConfiguredError,
    NotificationUserNotFoundError,
)

from app.modules.notifications.models import (
    NotificationChannel,
    NotificationStatus,
)

from app.modules.notifications.providers import (
    NotificationProviderRegistry,
    build_configured_provider_registry,
)

from app.modules.notifications.schemas import (
    DeliveryOutcomeRead,
    NotificationCreate,
    NotificationHistoryResponse,
    NotificationRead,
)

from app.modules.notifications.services import (
    MAX_PAGE_SIZE,
    DeliveryOutcome,
    NotificationService,
)


T = TypeVar("T")


# ---------------------------------------------------------------------
# HTTP status mapping
# ---------------------------------------------------------------------

_STATUS_BY_ERROR: dict[type[NotificationError], int] = {
    NotificationNotFoundError: status.HTTP_404_NOT_FOUND,
    NotificationUserNotFoundError: status.HTTP_404_NOT_FOUND,
    NotificationPaymentNotFoundError: status.HTTP_404_NOT_FOUND,
    InvalidNotificationChannelError: status.HTTP_422_UNPROCESSABLE_ENTITY,
    InvalidNotificationPayloadError: status.HTTP_422_UNPROCESSABLE_ENTITY,
    InvalidNotificationQueryError: status.HTTP_422_UNPROCESSABLE_ENTITY,
    InvalidNotificationStatusTransitionError: status.HTTP_409_CONFLICT,
    NotificationProviderNotConfiguredError: status.HTTP_503_SERVICE_UNAVAILABLE,
}


# ---------------------------------------------------------------------
# Integration dependencies
# ---------------------------------------------------------------------

def _not_wired(name: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_501_NOT_IMPLEMENTED,
        detail={
            "code": "dependency_not_wired",
            "message": f"{name} is not wired to the project yet.",
        },
    )


def get_db_session() -> Session:
    """Placeholder overridden by app.main."""
    raise _not_wired("get_db_session")


def get_current_user_id() -> uuid.UUID:
    """Placeholder overridden by app.main."""
    raise _not_wired("get_current_user_id")


def require_internal_access() -> None:
    """Placeholder overridden by app.main."""
    raise _not_wired("require_internal_access")


# ---------------------------------------------------------------------
# Notification provider registry
# ---------------------------------------------------------------------

@functools.lru_cache(maxsize=1)
def _configured_registry() -> NotificationProviderRegistry:
    """Build and cache the configured notification providers.

    Default configuration uses MOCK providers.
    Real providers are enabled through environment variables.
    """
    return build_configured_provider_registry()


def get_provider_registry() -> NotificationProviderRegistry:
    """Provide the shared configured provider registry."""
    return _configured_registry()


# ---------------------------------------------------------------------
# Notification service dependency
# ---------------------------------------------------------------------

def get_notification_service(
    session: Annotated[Session, Depends(get_db_session)],
    registry: Annotated[
        NotificationProviderRegistry,
        Depends(get_provider_registry),
    ],
) -> NotificationService:
    return NotificationService(
        session=session,
        providers=registry,
    )


# ---------------------------------------------------------------------
# Transaction helper
# ---------------------------------------------------------------------

def _run(
    session: Session,
    operation: Callable[[], T],
    *,
    write: bool,
) -> T:
    """Execute an operation and manage its transaction."""

    try:
        result = operation()

    except NotificationError as exc:
        session.rollback()

        raise HTTPException(
            status_code=_STATUS_BY_ERROR.get(
                type(exc),
                status.HTTP_400_BAD_REQUEST,
            ),
            detail={
                "code": exc.code,
                "message": exc.message,
            },
        ) from exc

    except Exception:
        session.rollback()
        raise

    if write:
        session.commit()

    return result


# ---------------------------------------------------------------------
# Response mapping
# ---------------------------------------------------------------------

def _outcome_to_schema(
    outcome: DeliveryOutcome,
) -> DeliveryOutcomeRead:

    return DeliveryOutcomeRead(
        notification=NotificationRead.model_validate(
            outcome.notification
        ),
        attempted=outcome.attempted,
        success=outcome.success,
        provider_name=outcome.provider_name,
        simulated=outcome.simulated,
        error=outcome.error,
        note=outcome.note,
    )


# ---------------------------------------------------------------------
# Reusable dependencies
# ---------------------------------------------------------------------

SessionDep = Annotated[
    Session,
    Depends(get_db_session),
]

ServiceDep = Annotated[
    NotificationService,
    Depends(get_notification_service),
]


# =====================================================================
# USER-FACING NOTIFICATION ROUTER
# =====================================================================

router = APIRouter(
    prefix="/notifications",
    tags=["notifications"],
)


@router.get(
    "",
    response_model=NotificationHistoryResponse,
)
def list_my_notifications(
    session: SessionDep,
    service: ServiceDep,
    current_user_id: Annotated[
        uuid.UUID,
        Depends(get_current_user_id),
    ],
    status_filter: Annotated[
        NotificationStatus | None,
        Query(alias="status"),
    ] = None,
    channel: NotificationChannel | None = None,
    payment_id: uuid.UUID | None = None,
    limit: Annotated[
        int,
        Query(ge=1, le=MAX_PAGE_SIZE),
    ] = 50,
    offset: Annotated[
        int,
        Query(ge=0),
    ] = 0,
) -> NotificationHistoryResponse:
    """Return the authenticated user's notification history."""

    def operation() -> NotificationHistoryResponse:
        page = service.list_user_notifications(
            current_user_id,
            status=status_filter,
            channel=channel,
            payment_id=payment_id,
            limit=limit,
            offset=offset,
        )

        return NotificationHistoryResponse(
            items=[
                NotificationRead.model_validate(notification)
                for notification in page.items
            ],
            total=page.total,
            limit=page.limit,
            offset=page.offset,
        )

    return _run(
        session,
        operation,
        write=False,
    )


@router.get(
    "/{notification_id}",
    response_model=NotificationRead,
)
def get_my_notification(
    notification_id: uuid.UUID,
    session: SessionDep,
    service: ServiceDep,
    current_user_id: Annotated[
        uuid.UUID,
        Depends(get_current_user_id),
    ],
) -> NotificationRead:
    """Return one notification owned by the authenticated user."""

    return _run(
        session,
        lambda: NotificationRead.model_validate(
            service.get_user_notification(
                current_user_id,
                notification_id,
            )
        ),
        write=False,
    )


# =====================================================================
# INTERNAL NOTIFICATION ROUTER
# =====================================================================

internal_router = APIRouter(
    prefix="/internal/notifications",
    tags=["notifications-internal"],
    dependencies=[
        Depends(require_internal_access),
    ],
)


@internal_router.post(
    "",
    response_model=NotificationRead,
    status_code=status.HTTP_201_CREATED,
)
def create_notification(
    body: NotificationCreate,
    session: SessionDep,
    service: ServiceDep,
) -> NotificationRead:
    """Create a notification."""

    return _run(
        session,
        lambda: NotificationRead.model_validate(
            service.create_notification(
                user_id=body.user_id,
                payment_id=body.payment_id,
                channel=body.channel,
                template_code=body.template_code,
                payload=body.payload,
            )
        ),
        write=True,
    )


@internal_router.post(
    "/{notification_id}/deliver",
    response_model=DeliveryOutcomeRead,
)
def deliver_notification(
    notification_id: uuid.UUID,
    session: SessionDep,
    service: ServiceDep,
) -> DeliveryOutcomeRead:
    """Perform the first delivery attempt."""

    return _run(
        session,
        lambda: _outcome_to_schema(
            service.deliver(notification_id)
        ),
        write=True,
    )


@internal_router.post(
    "/{notification_id}/retry",
    response_model=DeliveryOutcomeRead,
)
def retry_notification(
    notification_id: uuid.UUID,
    session: SessionDep,
    service: ServiceDep,
) -> DeliveryOutcomeRead:
    """Retry a failed notification."""

    return _run(
        session,
        lambda: _outcome_to_schema(
            service.retry(notification_id)
        ),
        write=True,
    )
