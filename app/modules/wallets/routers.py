"""Customer wallet endpoints (FR-3, FR-4, FR-25)."""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.modules.audit_logs.models import AuditLog
from app.modules.users.models import User, UserRole
from app.modules.users.routers import get_current_user
from app.modules.wallets.exceptions import WalletNotFoundError
from app.modules.wallets.services import LedgerService, WalletService

router = APIRouter(prefix="/wallets", tags=["Wallets"])


class TopUpRequest(BaseModel):
    amount: Decimal = Field(gt=0, le=10000, max_digits=12, decimal_places=2)


class Transaction(BaseModel):
    entry_type: str
    amount: Decimal
    bucket: str
    direction: str
    created_at: datetime


class WalletRead(BaseModel):
    available_balance: Decimal
    held_balance: Decimal
    currency: str
    transactions: list[Transaction]


def _wallet_of(user: User, db: Session):
    if user.role != UserRole.CUSTOMER.value:
        raise HTTPException(status_code=403, detail="Customer role required")
    wallets = WalletService(db)
    try:
        return wallets.get_wallet_by_user_id(user.user_id)
    except WalletNotFoundError:
        # Accounts registered before wallets were created automatically.
        return wallets.create_wallet(user.user_id)


def _read(db: Session, wallet) -> WalletRead:
    entries = LedgerService(db).list_entries(wallet.wallet_id)
    return WalletRead(
        available_balance=wallet.available_balance,
        held_balance=wallet.held_balance,
        currency=wallet.currency,
        transactions=[
            Transaction(entry_type=e.entry_type, amount=e.amount, bucket=e.balance_bucket,
                        direction=e.direction, created_at=e.created_at)
            for e in entries
        ],
    )


@router.get("/me", response_model=WalletRead)
def get_my_wallet(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    wallet = _wallet_of(user, db)
    result = _read(db, wallet)
    db.commit()
    return result


@router.post("/me/top-up", response_model=WalletRead)
def top_up_my_wallet(payload: TopUpRequest, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Simulated card top-up."""
    wallet = _wallet_of(user, db)
    entry = LedgerService(db).top_up(wallet.wallet_id, payload.amount, description="Simulated card top-up")
    db.add(AuditLog(actor_user_id=user.user_id, action_type="WALLET_TOP_UP", entity_type="wallet",
                    entity_id=wallet.wallet_id, new_value={"amount": str(entry.amount)},
                    reason="Simulated card top-up"))
    db.commit()
    db.refresh(wallet)
    return _read(db, wallet)
