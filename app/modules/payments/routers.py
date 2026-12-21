from uuid import UUID
import hashlib
import hmac
import json
import logging
import os

from fastapi import APIRouter, Depends, HTTPException, status, Request, Header
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.modules.audit_logs.models import AuditLog
from app.integrations.payment_notifications import PaymentNotificationsAdapter
from app.integrations.biller_adapter import build_biller_adapter_from_env
from app.modules.payments.exceptions import (
    IdempotencyConflictError, InvalidPaymentTransitionError, PaymentError,
    PaymentLimitError, PaymentNotFoundError, PaymentValidationError,
    VelocityLimitExceededError,
)
from app.modules.payments.schemas import (
    PaymentCreate,
    PaymentRead,
    PaymentResolveRequest,
)
from app.modules.payments.models import PaymentState
from app.modules.payments.services import BillerAdapter, PaymentService
from app.modules.payments.settlement_reconciliation import SettlementCSVError, SettlementReconciliationService
from app.modules.users.models import User, UserRole
from app.modules.users.routers import get_current_user

router = APIRouter(prefix="/payments", tags=["Payments"])
logger = logging.getLogger(__name__)


def get_biller_adapter() -> BillerAdapter:
    """Build the configured adapter; the safe Unknown adapter is the default."""
    try:
        return build_biller_adapter_from_env()
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Biller adapter configuration is invalid.",
        ) from exc


def _raise_http(exc: Exception) -> None:
    if isinstance(exc, PaymentNotFoundError): code = status.HTTP_404_NOT_FOUND
    elif isinstance(exc, IdempotencyConflictError): code = status.HTTP_409_CONFLICT
    elif isinstance(exc, PaymentLimitError): code = status.HTTP_422_UNPROCESSABLE_ENTITY
    elif isinstance(exc, (PaymentValidationError, InvalidPaymentTransitionError)): code = status.HTTP_400_BAD_REQUEST
    else: code = status.HTTP_400_BAD_REQUEST
    raise HTTPException(status_code=code, detail=str(exc)) from exc

@router.post("", response_model=PaymentRead, status_code=status.HTTP_201_CREATED)
def create_payment(
    payload: PaymentCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    biller_adapter: BillerAdapter = Depends(get_biller_adapter),
):
    if current_user.role not in (UserRole.CUSTOMER.value, UserRole.AGENT.value):
        raise HTTPException(status_code=403, detail="Customer or Agent role required")
    if current_user.role == UserRole.AGENT.value:
        if payload.customer_id is None:
            raise HTTPException(status_code=422, detail="customer_id is required for agent-assisted payment")
        customer_id = payload.customer_id
        payload.agent_id = current_user.user_id
    else:
        customer_id = current_user.user_id
        if payload.customer_id is not None:
            raise HTTPException(status_code=400, detail="Customers cannot submit customer_id")
        payload.agent_id = None
    try:
        payment = PaymentService(
            db,
            adapter=biller_adapter,
            notifier=PaymentNotificationsAdapter(db),
        ).create_payment(customer_id=customer_id, data=payload)
        db.commit()
        db.refresh(payment)
        return payment
    except VelocityLimitExceededError as exc:
        # The block must survive even though this payment request is rejected.
        try:
            db.commit()
        except Exception:
            db.rollback()
            raise

        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=str(exc),
        ) from exc

    except PaymentError as exc:
        db.rollback()
        _raise_http(exc)

@router.get("/{payment_id}", response_model=PaymentRead)
def get_payment(payment_id: UUID, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    try:
        service = PaymentService(db)
        if current_user.role == UserRole.SUPPORT.value:
            payment = service.get_payment(payment_id)
        else:
            payment = service.get_payment(payment_id, customer_id=current_user.user_id)
        return payment
    except PaymentError as exc:
        _raise_http(exc)


@router.post("/{payment_id}/resolve", response_model=PaymentRead)
def resolve_payment(
    payment_id: UUID,
    payload: PaymentResolveRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Resolve an ambiguous payment; only Admin and Support may decide."""
    if current_user.role not in (UserRole.ADMIN.value, UserRole.SUPPORT.value):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin or Support role is required to reconcile payments.",
        )

    try:
        payment = PaymentService(
            db,
            notifier=PaymentNotificationsAdapter(db),
        ).resolve_unknown(payment_id, payload.result)

        # resolve_unknown only succeeds from Unknown. Keep the audit record in
        # the same outer transaction as the ledger movements and payment state.
        db.add(
            AuditLog(
                actor_user_id=current_user.user_id,
                action_type="PAYMENT_RECONCILED",
                entity_type="payment",
                entity_id=payment.payment_id,
                old_value={"current_state": PaymentState.UNKNOWN.value},
                new_value={
                    "current_state": payment.current_state,
                    "resolution": payload.result,
                },
                reason=payload.reason,
            )
        )
        db.commit()
        db.refresh(payment)
        return payment
    except InvalidPaymentTransitionError as exc:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except PaymentError as exc:
        db.rollback()
        _raise_http(exc)
    except Exception:
        db.rollback()
        raise


@router.post("/callbacks/topupnet", tags=["Biller Callbacks"])
async def topupnet_callback(
    request: Request,
    db: Session = Depends(get_db),
    signature: str = Header(
        default="",
        alias="X-TopUpNet-Signature",
    ),
):
    """Receive and safely process TopUpNet's asynchronous payment result."""

    secret = os.getenv("PAYLINK_TOPUPNET_CALLBACK_SECRET", "")

    if not secret:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="TopUpNet callback authentication is not configured.",
        )

    raw_body = await request.body()

    expected_signature = (
        "sha256="
        + hmac.new(
            secret.encode("utf-8"),
            raw_body,
            hashlib.sha256,
        ).hexdigest()
    )

    if not signature or not hmac.compare_digest(
        signature,
        expected_signature,
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid TopUpNet callback signature.",
        )

    try:
        payload = json.loads(raw_body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid callback JSON.",
        )

    if not isinstance(payload, dict):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Callback body must be a JSON object.",
        )

    reference = payload.get("clientReference")
    callback_status = payload.get("status")

    if not isinstance(reference, str) or not reference.strip():
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="clientReference is required.",
        )

    if not isinstance(callback_status, str):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Callback status is required.",
        )

    callback_status = callback_status.strip().lower()

    result_map = {
        "success": PaymentState.COMPLETED.value,
        "failed": PaymentState.FAILED.value,
    }

    result = result_map.get(callback_status)

    if result is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="TopUpNet status must be success or failed.",
        )

    reference = reference.strip()

    try:
        payment, processed = PaymentService(
            db,
            notifier=PaymentNotificationsAdapter(db),
        ).resolve_topupnet_callback(
            reference=reference,
            result=result,
        )

        if payment is None:
            logger.warning(
                "Ignored TopUpNet callback for unknown or non-TopUpNet reference %s",
                reference,
            )
            db.commit()
            return {
                "status": "ignored",
                "reference": reference,
            }

        if not processed:
            logger.warning(
                "Ignored duplicate or ineligible TopUpNet callback for %s; state=%s",
                reference,
                payment.current_state,
            )
            db.commit()
            return {
                "status": "ignored",
                "reference": reference,
            }

        db.commit()

        return {
            "status": "processed",
            "reference": reference,
            "paymentState": payment.current_state,
        }

    except PaymentError as exc:
        db.rollback()
        _raise_http(exc)
    except Exception:
        db.rollback()
        raise


@router.post("/reconciliation/settlement", tags=["Reconciliation"])
async def upload_settlement_csv(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Import a biller settlement CSV; Admin and Support only."""

    if current_user.role not in (
        UserRole.ADMIN.value,
        UserRole.SUPPORT.value,
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin or Support role is required to upload settlement files.",
        )

    content = await request.body()

    try:
        report = SettlementReconciliationService(
            db,
            actor_user_id=current_user.user_id,
            notifier=PaymentNotificationsAdapter(db),
        ).process(content)

        db.commit()
        return report

    except SettlementCSVError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc

    except PaymentError as exc:
        db.rollback()
        _raise_http(exc)

    except Exception:
        db.rollback()
        raise
