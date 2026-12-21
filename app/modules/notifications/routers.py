"""HTTP layer for the Notifications module. Thin: parse, call service, map errors.

Two routers are exposed:

* ``router``          - user-facing, read-only history for the authenticated user.
* ``internal_router`` - create / deliver / retry. For system or demo use only;
                        it must sit behind internal access control.

Authentication, roles and the DB session are NOT defined in this module (roles
are unspecified in the requirements, A-23). The three dependency functions
below are fail-closed placeholders (HTTP 501) that the integrator must wire to
the project's real ones, e.g. ``app.dependency_overrides[get_db_session] = ...``
or by replacing them with imports from the project's core/auth modules.

This is the transaction owner for HTTP calls: it finalizes the transaction
after a successful service call and rolls back on a domain error.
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
from app.modules.notifications.models import NotificationChannel, NotificationStatus
from app.modules.notifications.providers import (
    NotificationProviderRegistry,
    build_mock_provider_registry,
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


# --- Integration placeholders (fail closed until wired) ----------------------

def _not_wired(name: str) -> HTTPException:
    return HTTPException(
        status.HTTP_501_NOT_IMPLEMENTED,
        detail={"code": "dependency_not_wired", "message": f"{name} is not wired to the project yet."},
    )


def get_db_session() -> Session:
    raise _not_wired("get_db_session")


def get_current_user_id() -> uuid.UUID:
    raise _not_wired("get_current_user_id")


def require_internal_access() -> None:
    raise _not_wired("require_internal_access")


@functools.lru_cache(maxsize=1)
def _demo_registry() -> NotificationProviderRegistry:
    return build_mock_provider_registry()


def get_provider_registry() -> NotificationProviderRegistry:
    """Demo wiring: MOCK providers only. Override with real providers in production."""
    return _demo_registry()


def get_notification_service(
    session: Annotated[Session, Depends(get_db_session)],
    registry: Annotated[NotificationProviderRegistry, Depends(get_provider_registry)],
) -> NotificationService:
    return NotificationService(session, registry)


# --- Helpers -----------------------------------------------------------------

def _run(session: Session, operation: Callable[[], T], *, write: bool) -> T:
    """Run ``operation``; the response schema is built inside it, before finalizing."""
    try:
        result = operation()
    except NotificationError as exc:
        session.rollback()
        raise HTTPException(
            _STATUS_BY_ERROR.get(type(exc), status.HTTP_400_BAD_REQUEST),
            detail={"code": exc.code, "message": exc.message},
        ) from exc
    except Exception:
        session.rollback()
        raise
    if write:
        session.commit()
    return result


def _outcome_to_schema(outcome: DeliveryOutcome) -> DeliveryOutcomeRead:
    return DeliveryOutcomeRead(
        notification=NotificationRead.model_validate(outcome.notification),
        attempted=outcome.attempted,
        success=outcome.success,
        provider_name=outcome.provider_name,
        simulated=outcome.simulated,
        error=outcome.error,
        note=outcome.note,
    )


SessionDep = Annotated[Session, Depends(get_db_session)]
ServiceDep = Annotated[NotificationService, Depends(get_notification_service)]

# --- User-facing router ------------------------------------------------------

router = APIRouter(prefix="/notifications", tags=["notifications"])


@router.get("", response_model=NotificationHistoryResponse)
def list_my_notifications(
    session: SessionDep,
    service: ServiceDep,
    current_user_id: Annotated[uuid.UUID, Depends(get_current_user_id)],
    status_filter: Annotated[NotificationStatus | None, Query(alias="status")] = None,
    channel: NotificationChannel | None = None,
    payment_id: uuid.UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> NotificationHistoryResponse:
    def op() -> NotificationHistoryResponse:
        page = service.list_user_notifications(
            current_user_id,
            status=status_filter,
            channel=channel,
            payment_id=payment_id,
            limit=limit,
            offset=offset,
        )
        return NotificationHistoryResponse(
            items=[NotificationRead.model_validate(n) for n in page.items],
            total=page.total,
            limit=page.limit,
            offset=page.offset,
        )

    return _run(session, op, write=False)


@router.get("/{notification_id}", response_model=NotificationRead)
def get_my_notification(
    notification_id: uuid.UUID,
    session: SessionDep,
    service: ServiceDep,
    current_user_id: Annotated[uuid.UUID, Depends(get_current_user_id)],
) -> NotificationRead:
    return _run(
        session,
        lambda: NotificationRead.model_validate(
            service.get_user_notification(current_user_id, notification_id)
        ),
        write=False,
    )


# --- Internal router ---------------------------------------------------------

internal_router = APIRouter(
    prefix="/internal/notifications",
    tags=["notifications-internal"],
    dependencies=[Depends(require_internal_access)],
)


@internal_router.post("", response_model=NotificationRead, status_code=status.HTTP_201_CREATED)
def create_notification(
    body: NotificationCreate, session: SessionDep, service: ServiceDep
) -> NotificationRead:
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


@internal_router.post("/{notification_id}/deliver", response_model=DeliveryOutcomeRead)
def deliver_notification(
    notification_id: uuid.UUID, session: SessionDep, service: ServiceDep
) -> DeliveryOutcomeRead:
    return _run(session, lambda: _outcome_to_schema(service.deliver(notification_id)), write=True)


@internal_router.post("/{notification_id}/retry", response_model=DeliveryOutcomeRead)
def retry_notification(
    notification_id: uuid.UUID, session: SessionDep, service: ServiceDep
) -> DeliveryOutcomeRead:
    return _run(session, lambda: _outcome_to_schema(service.retry(notification_id)), write=True)
