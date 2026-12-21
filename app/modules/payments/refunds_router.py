from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.modules.payments.refund_services import (
    RefundConflictError, RefundForbiddenError, RefundManagementService,
    RefundNotFoundError, RefundValidationError,
)
from app.modules.payments.schemas import RefundCreate, RefundRead, RefundReview
from app.modules.users.models import User, UserRole
from app.modules.users.routers import get_current_user

router = APIRouter(tags=["Refunds"])


def _raise_refund_http(exc: Exception) -> None:
    if isinstance(exc, RefundNotFoundError):
        code = status.HTTP_404_NOT_FOUND
    elif isinstance(exc, RefundForbiddenError):
        code = status.HTTP_403_FORBIDDEN
    elif isinstance(exc, RefundConflictError):
        code = status.HTTP_409_CONFLICT
    elif isinstance(exc, RefundValidationError):
        code = status.HTTP_422_UNPROCESSABLE_ENTITY
    else:
        code = status.HTTP_400_BAD_REQUEST
    raise HTTPException(status_code=code, detail=str(exc)) from exc


@router.post(
    "/payments/{payment_id}/refunds",
    response_model=RefundRead,
    status_code=status.HTTP_201_CREATED,
)
def create_refund_request(
    payment_id: UUID,
    payload: RefundCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> RefundRead:
    if current_user.role != UserRole.CUSTOMER.value:
        raise HTTPException(status_code=403, detail="Customer role is required to request a refund.")
    try:
        request = RefundManagementService(db).request_refund(
            payment_id=payment_id,
            customer=current_user,
            amount=payload.refund_amount,
            reason=payload.reason,
        )
        db.commit()
        db.refresh(request)
        return RefundRead.model_validate(request)
    except (RefundNotFoundError, RefundForbiddenError, RefundConflictError, RefundValidationError) as exc:
        db.rollback()
        _raise_refund_http(exc)


@router.post(
    "/refunds/{refund_id}/review",
    response_model=RefundRead,
    status_code=status.HTTP_200_OK,
)
def review_refund_request(
    refund_id: UUID,
    payload: RefundReview,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> RefundRead:
    if current_user.role != UserRole.SUPPORT.value:
        raise HTTPException(status_code=403, detail="Support role is required to review refunds.")
    try:
        request = RefundManagementService(db).review_refund(
            refund_id=refund_id,
            support_user=current_user,
            decision=payload.decision,
            reason=payload.reason,
        )
        db.commit()
        db.refresh(request)
        return RefundRead.model_validate(request)
    except (RefundNotFoundError, RefundForbiddenError, RefundConflictError, RefundValidationError) as exc:
        db.rollback()
        _raise_refund_http(exc)
