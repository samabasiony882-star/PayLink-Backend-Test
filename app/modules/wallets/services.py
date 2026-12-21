import uuid
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from sqlalchemy import case, func, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.modules.payments.models import Payment, PaymentState
from app.modules.users.models import User
from app.modules.wallets.exceptions import (
    DuplicateOperationError,
    InsufficientAvailableBalanceError,
    InsufficientHeldBalanceError,
    InvalidAmountError,
    InvalidOperationStateError,
    OwnershipMismatchError,
    PaymentNotFoundError,
    UnsupportedLedgerOperationError,
    UserNotFoundError,
    WalletAlreadyExistsError,
    WalletError,
    WalletNotFoundError,
)
from app.modules.wallets.models import (
    BalanceBucket,
    EntryDirection,
    EntryType,
    LedgerEntry,
    Wallet,
)

_ZERO = Decimal("0.00")
_CENT = Decimal("0.01")
_MAX_MONEY = Decimal("9999999999.99")
_AGENT_COMMISSION_RATE = Decimal("0.40")
SUPPORTED_CURRENCIES = frozenset({"EGP"})


@dataclass(frozen=True)
class WalletBalances:
    """Snapshot of a wallet's available and held balances."""

    wallet_id: uuid.UUID
    currency: str
    available_balance: Decimal
    held_balance: Decimal


@dataclass(frozen=True)
class PaymentSettlementResult:
    """Result of atomically settling a completed payment in the ledger."""

    final_charge: LedgerEntry
    fee: LedgerEntry | None
    commission: LedgerEntry | None


def _validate_positive_amount(amount: object) -> Decimal:
    """Validate that an amount is a finite, strictly positive 2dp Decimal."""
    if isinstance(amount, bool) or not isinstance(amount, Decimal):
        raise InvalidAmountError("Amount must be a Decimal instance.")
    if not amount.is_finite():
        raise InvalidAmountError("Amount must be a finite Decimal value.")
    if amount <= _ZERO:
        raise InvalidAmountError("Amount must be strictly greater than zero.")
    try:
        quantized = amount.quantize(_CENT)
    except InvalidOperation as exc:
        raise InvalidAmountError("Amount exceeds supported decimal precision.") from exc
    if quantized != amount:
        raise InvalidAmountError("Amount must have at most 2 decimal places.")
    if quantized > _MAX_MONEY:
        raise InvalidAmountError("Amount exceeds maximum supported value (Numeric(12, 2)).")
    return quantized


def _validate_currency(currency: str) -> str:
    if not isinstance(currency, str) or currency not in SUPPORTED_CURRENCIES:
        supported = ", ".join(sorted(SUPPORTED_CURRENCIES))
        raise WalletError(
            f"Unsupported currency {currency!r}. Supported ISO 4217 codes: {supported}."
        )
    return currency


def _calculate_commission(service_fee: Decimal) -> Decimal:
    """Calculate agent commission as 40% of service_fee, rounded half-up to 2 decimals."""
    return (service_fee * _AGENT_COMMISSION_RATE).quantize(
        _CENT, rounding=ROUND_HALF_UP
    )


class WalletService:
    """Service layer for PayLink wallet creation, lookup, and balance reads.

    Transaction ownership:
        Methods never call ``session.commit()``. Write operations run inside a
        savepoint (``session.begin_nested()``) so callers control the outer
        transaction boundary without partial state or broken sessions.
    """

    def __init__(self, session: Session) -> None:
        self._session = session

    def create_wallet(self, user_id: uuid.UUID, currency: str = "EGP") -> Wallet:
        """Create a single zero-balance wallet for an existing user."""
        normalized_currency = _validate_currency(currency)

        user_exists = self._session.scalar(
            select(User.user_id).where(User.user_id == user_id)
        )
        if user_exists is None:
            raise UserNotFoundError(f"User {user_id} was not found.")

        existing = self._session.scalar(
            select(Wallet.wallet_id).where(Wallet.user_id == user_id)
        )
        if existing is not None:
            raise WalletAlreadyExistsError(f"Wallet already exists for user {user_id}.")

        wallet = Wallet(
            user_id=user_id,
            currency=normalized_currency,
            available_balance=_ZERO,
            held_balance=_ZERO,
        )
        try:
            with self._session.begin_nested():
                self._session.add(wallet)
                self._session.flush()
        except IntegrityError as exc:
            raise WalletAlreadyExistsError(
                f"Wallet already exists for user {user_id}."
            ) from exc
        except SQLAlchemyError as exc:
            raise WalletError("Failed to create wallet due to a database error.") from exc
        return wallet

    def get_wallet(self, wallet_id: uuid.UUID) -> Wallet:
        """Retrieve a wallet by its primary key."""
        wallet = self._session.scalar(
            select(Wallet).where(Wallet.wallet_id == wallet_id)
        )
        if wallet is None:
            raise WalletNotFoundError(f"Wallet {wallet_id} was not found.")
        return wallet

    def get_wallet_by_user_id(self, user_id: uuid.UUID) -> Wallet:
        """Retrieve a wallet by its owning user's ID."""
        wallet = self._session.scalar(
            select(Wallet).where(Wallet.user_id == user_id)
        )
        if wallet is None:
            raise WalletNotFoundError(f"Wallet for user {user_id} was not found.")
        return wallet

    def get_balances(self, wallet_id: uuid.UUID) -> WalletBalances:
        """Return cached available and held balances for a wallet."""
        wallet = self.get_wallet(wallet_id)
        return WalletBalances(
            wallet_id=wallet.wallet_id,
            currency=wallet.currency,
            available_balance=wallet.available_balance,
            held_balance=wallet.held_balance,
        )

    def get_balances_by_user_id(self, user_id: uuid.UUID) -> WalletBalances:
        """Return cached available and held balances for a user's wallet."""
        wallet = self.get_wallet_by_user_id(user_id)
        return WalletBalances(
            wallet_id=wallet.wallet_id,
            currency=wallet.currency,
            available_balance=wallet.available_balance,
            held_balance=wallet.held_balance,
        )

    def calculate_ledger_balances(self, wallet_id: uuid.UUID) -> WalletBalances:
        """Recompute available and held balances from ledger entries (source of truth).

        Per ID-11, each bucket balance equals ``SUM(CREDIT) - SUM(DEBIT)``.
        """
        wallet = self.get_wallet(wallet_id)

        signed_amount = case(
            (LedgerEntry.direction == EntryDirection.CREDIT.value, LedgerEntry.amount),
            else_=-LedgerEntry.amount,
        )
        rows = self._session.execute(
            select(
                LedgerEntry.balance_bucket,
                func.coalesce(func.sum(signed_amount), _ZERO),
            )
            .where(LedgerEntry.wallet_id == wallet_id)
            .group_by(LedgerEntry.balance_bucket)
        ).all()

        totals = {bucket: Decimal(total).quantize(_CENT) for bucket, total in rows}
        return WalletBalances(
            wallet_id=wallet.wallet_id,
            currency=wallet.currency,
            available_balance=totals.get(BalanceBucket.AVAILABLE.value, _ZERO),
            held_balance=totals.get(BalanceBucket.HELD.value, _ZERO),
        )


class LedgerService:
    """Service layer for atomic, ledger-backed wallet financial movements.

    Transaction & concurrency strategy:
        - Methods never call ``session.commit()``; the caller owns commit/rollback.
        - Every mutating operation executes inside ``session.begin_nested()``
          (a SQL SAVEPOINT) so failures roll back both ledger entries and cached
          wallet balance updates atomically without breaking an outer transaction.
        - Lock ordering is strictly ``Payment`` row (if applicable) followed by
          ``Wallet`` row using ``SELECT ... FOR UPDATE`` on PostgreSQL to prevent
          race conditions and AB-BA deadlocks.
    """

    def __init__(self, session: Session) -> None:
        self._session = session

    def _lock_payment(self, payment_id: uuid.UUID) -> Payment:
        payment = self._session.scalar(
            select(Payment)
            .where(Payment.payment_id == payment_id)
            .with_for_update()
        )
        if payment is None:
            raise PaymentNotFoundError(f"Payment {payment_id} was not found.")
        return payment

    def _lock_wallet(self, wallet_id: uuid.UUID) -> Wallet:
        wallet = self._session.scalar(
            select(Wallet)
            .where(Wallet.wallet_id == wallet_id)
            .with_for_update()
        )
        if wallet is None:
            raise WalletNotFoundError(f"Wallet {wallet_id} was not found.")
        return wallet

    def _lock_wallets(self, *wallet_ids: uuid.UUID) -> dict[uuid.UUID, Wallet]:
        """Lock one or more wallets in ascending UUID order to avoid AB-BA deadlocks."""
        locked: dict[uuid.UUID, Wallet] = {}
        for wid in sorted(set(wallet_ids)):
            locked[wid] = self._lock_wallet(wid)
        return locked

    def _ensure_commission_prerequisites(self, payment: Payment) -> None:
        """Require completed customer-side ledger movements before crediting commission."""
        if self._has_entry(payment.payment_id, EntryType.RELEASE):
            raise InvalidOperationStateError(
                f"Cannot credit commission for payment {payment.payment_id} after funds were released."
            )
        if not self._has_entry(payment.payment_id, EntryType.FINAL_CHARGE):
            raise InvalidOperationStateError(
                f"Cannot credit commission for payment {payment.payment_id} before FinalCharge is recorded."
            )
        if payment.service_fee > _ZERO and not self._has_entry(
            payment.payment_id, EntryType.FEE
        ):
            raise InvalidOperationStateError(
                f"Cannot credit commission for payment {payment.payment_id} before Fee is recorded."
            )

    def _ensure_not_recorded(
        self,
        payment_id: uuid.UUID,
        entry_type: EntryType,
        *,
        message: str,
    ) -> None:
        existing_id = self._session.scalar(
            select(LedgerEntry.entry_id)
            .where(
                LedgerEntry.payment_id == payment_id,
                LedgerEntry.entry_type == entry_type.value,
            )
            .limit(1)
        )
        if existing_id is not None:
            raise DuplicateOperationError(message)

    def _has_entry(self, payment_id: uuid.UUID, entry_type: EntryType) -> bool:
        return (
            self._session.scalar(
                select(LedgerEntry.entry_id)
                .where(
                    LedgerEntry.payment_id == payment_id,
                    LedgerEntry.entry_type == entry_type.value,
                )
                .limit(1)
            )
            is not None
        )

    def _get_exact_held_amount(
        self,
        wallet_id: uuid.UUID,
        payment_id: uuid.UUID,
    ) -> Decimal:
        """Return the exact amount previously held for a payment on a wallet."""
        rows = self._session.scalars(
            select(LedgerEntry).where(
                LedgerEntry.wallet_id == wallet_id,
                LedgerEntry.payment_id == payment_id,
                LedgerEntry.entry_type == EntryType.HOLD.value,
            )
        ).all()
        if not rows:
            raise InvalidOperationStateError(
                f"No Hold entries exist for payment {payment_id} on wallet {wallet_id}."
            )
        avail_debits = [
            e.amount
            for e in rows
            if e.balance_bucket == BalanceBucket.AVAILABLE.value
            and e.direction == EntryDirection.DEBIT.value
        ]
        held_credits = [
            e.amount
            for e in rows
            if e.balance_bucket == BalanceBucket.HELD.value
            and e.direction == EntryDirection.CREDIT.value
        ]
        if len(avail_debits) != 1 or len(held_credits) != 1:
            raise InvalidOperationStateError(
                f"Hold entries for payment {payment_id} are incomplete or corrupted."
            )
        if avail_debits[0] != held_credits[0]:
            raise InvalidOperationStateError(
                f"Hold debit/credit amounts do not match for payment {payment_id}."
            )
        return held_credits[0]

    def _apply_entry(
        self,
        wallet: Wallet,
        *,
        entry_type: EntryType,
        amount: Decimal,
        bucket: BalanceBucket,
        direction: EntryDirection,
        payment_id: uuid.UUID | None = None,
        description: str | None = None,
    ) -> LedgerEntry:
        """Create one LedgerEntry and update the matching cached Wallet balance."""
        validated_amount = _validate_positive_amount(amount)

        if bucket is BalanceBucket.AVAILABLE:
            new_balance = (
                wallet.available_balance + validated_amount
                if direction is EntryDirection.CREDIT
                else wallet.available_balance - validated_amount
            )
            if new_balance < _ZERO:
                raise InsufficientAvailableBalanceError(
                    f"Wallet {wallet.wallet_id} has insufficient available balance."
                )
            wallet.available_balance = new_balance
        else:
            new_balance = (
                wallet.held_balance + validated_amount
                if direction is EntryDirection.CREDIT
                else wallet.held_balance - validated_amount
            )
            if new_balance < _ZERO:
                raise InsufficientHeldBalanceError(
                    f"Wallet {wallet.wallet_id} has insufficient held balance."
                )
            wallet.held_balance = new_balance

        entry = LedgerEntry(
            wallet_id=wallet.wallet_id,
            payment_id=payment_id,
            entry_type=entry_type.value,
            amount=validated_amount,
            balance_bucket=bucket.value,
            direction=direction.value,
            description=description,
        )
        self._session.add(entry)
        return entry

    def top_up(
        self,
        wallet_id: uuid.UUID,
        amount: Decimal,
        description: str | None = None,
    ) -> LedgerEntry:
        """Credit a wallet's Available balance with no associated payment (ID-10)."""
        validated_amount = _validate_positive_amount(amount)
        try:
            with self._session.begin_nested():
                wallet = self._lock_wallet(wallet_id)
                entry = self._apply_entry(
                    wallet,
                    entry_type=EntryType.TOP_UP,
                    amount=validated_amount,
                    bucket=BalanceBucket.AVAILABLE,
                    direction=EntryDirection.CREDIT,
                    payment_id=None,
                    description=description,
                )
                self._session.flush()
        except WalletError:
            raise
        except SQLAlchemyError as exc:
            raise WalletError("Failed to record top-up due to a database error.") from exc
        return entry

    def hold_funds(
        self,
        wallet_id: uuid.UUID,
        payment_id: uuid.UUID,
        description: str | None = None,
    ) -> tuple[LedgerEntry, LedgerEntry]:
        """Atomically move payment.total_amount from Available to Held (ID-10)."""
        try:
            with self._session.begin_nested():
                payment = self._lock_payment(payment_id)
                wallet = self._lock_wallet(wallet_id)

                if wallet.user_id != payment.customer_id:
                    raise OwnershipMismatchError(
                        f"Wallet {wallet_id} does not belong to customer of payment {payment_id}."
                    )
                if payment.current_state != PaymentState.INITIATED.value:
                    raise InvalidOperationStateError(
                        f"Cannot hold funds for payment {payment_id} in state '{payment.current_state}'."
                    )
                self._ensure_not_recorded(
                    payment_id,
                    EntryType.HOLD,
                    message=f"Funds have already been held for payment {payment_id}.",
                )

                total_amount = _validate_positive_amount(payment.total_amount)
                if wallet.available_balance < total_amount:
                    raise InsufficientAvailableBalanceError(
                        f"Wallet {wallet_id} has insufficient available balance to hold {total_amount}."
                    )

                debit_entry = self._apply_entry(
                    wallet,
                    entry_type=EntryType.HOLD,
                    amount=total_amount,
                    bucket=BalanceBucket.AVAILABLE,
                    direction=EntryDirection.DEBIT,
                    payment_id=payment.payment_id,
                    description=description,
                )
                credit_entry = self._apply_entry(
                    wallet,
                    entry_type=EntryType.HOLD,
                    amount=total_amount,
                    bucket=BalanceBucket.HELD,
                    direction=EntryDirection.CREDIT,
                    payment_id=payment.payment_id,
                    description=description,
                )
                self._session.flush()
        except WalletError:
            raise
        except SQLAlchemyError as exc:
            raise WalletError("Failed to hold funds due to a database error.") from exc
        return debit_entry, credit_entry

    def release_held_funds(
        self,
        wallet_id: uuid.UUID,
        payment_id: uuid.UUID,
        description: str | None = None,
    ) -> tuple[LedgerEntry, LedgerEntry]:
        """Atomically return previously held funds from Held to Available (ID-10)."""
        try:
            with self._session.begin_nested():
                payment = self._lock_payment(payment_id)
                wallet = self._lock_wallet(wallet_id)

                if wallet.user_id != payment.customer_id:
                    raise OwnershipMismatchError(
                        f"Wallet {wallet_id} does not belong to customer of payment {payment_id}."
                    )
                if payment.current_state != PaymentState.FAILED.value:
                    raise InvalidOperationStateError(
                        f"Cannot release held funds for payment {payment_id} in state '{payment.current_state}'."
                    )
                self._ensure_not_recorded(
                    payment_id,
                    EntryType.RELEASE,
                    message=f"Held funds have already been released for payment {payment_id}.",
                )
                if self._has_entry(payment_id, EntryType.FINAL_CHARGE) or self._has_entry(
                    payment_id, EntryType.FEE
                ):
                    raise InvalidOperationStateError(
                        f"Cannot release funds for payment {payment_id} after final charge or fee deduction."
                    )

                held_amount = self._get_exact_held_amount(wallet.wallet_id, payment.payment_id)
                if wallet.held_balance < held_amount:
                    raise InsufficientHeldBalanceError(
                        f"Wallet {wallet_id} has insufficient held balance to release {held_amount}."
                    )

                debit_entry = self._apply_entry(
                    wallet,
                    entry_type=EntryType.RELEASE,
                    amount=held_amount,
                    bucket=BalanceBucket.HELD,
                    direction=EntryDirection.DEBIT,
                    payment_id=payment.payment_id,
                    description=description,
                )
                credit_entry = self._apply_entry(
                    wallet,
                    entry_type=EntryType.RELEASE,
                    amount=held_amount,
                    bucket=BalanceBucket.AVAILABLE,
                    direction=EntryDirection.CREDIT,
                    payment_id=payment.payment_id,
                    description=description,
                )
                self._session.flush()
        except WalletError:
            raise
        except SQLAlchemyError as exc:
            raise WalletError(
                "Failed to release held funds due to a database error."
            ) from exc
        return debit_entry, credit_entry

    def record_final_charge(
        self,
        wallet_id: uuid.UUID,
        payment_id: uuid.UUID,
        description: str | None = None,
    ) -> LedgerEntry:
        """Debit payment.bill_amount from Held for a completed payment (ID-10)."""
        try:
            with self._session.begin_nested():
                payment = self._lock_payment(payment_id)
                wallet = self._lock_wallet(wallet_id)

                if wallet.user_id != payment.customer_id:
                    raise OwnershipMismatchError(
                        f"Wallet {wallet_id} does not belong to customer of payment {payment_id}."
                    )
                if payment.current_state != PaymentState.COMPLETED.value:
                    raise InvalidOperationStateError(
                        f"Cannot record final charge for payment {payment_id} in state '{payment.current_state}'."
                    )
                self._ensure_not_recorded(
                    payment_id,
                    EntryType.FINAL_CHARGE,
                    message=f"FinalCharge has already been recorded for payment {payment_id}.",
                )
                if self._has_entry(payment_id, EntryType.RELEASE):
                    raise InvalidOperationStateError(
                        f"Cannot record final charge for payment {payment_id} after funds were released."
                    )

                held_amount = self._get_exact_held_amount(wallet.wallet_id, payment.payment_id)
                bill_amount = _validate_positive_amount(payment.bill_amount)
                if bill_amount > held_amount:
                    raise InvalidOperationStateError(
                        f"Bill amount {bill_amount} exceeds held amount {held_amount} for payment {payment_id}."
                    )
                if wallet.held_balance < bill_amount:
                    raise InsufficientHeldBalanceError(
                        f"Wallet {wallet_id} has insufficient held balance for final charge {bill_amount}."
                    )

                entry = self._apply_entry(
                    wallet,
                    entry_type=EntryType.FINAL_CHARGE,
                    amount=bill_amount,
                    bucket=BalanceBucket.HELD,
                    direction=EntryDirection.DEBIT,
                    payment_id=payment.payment_id,
                    description=description,
                )
                self._session.flush()
        except WalletError:
            raise
        except SQLAlchemyError as exc:
            raise WalletError(
                "Failed to record final charge due to a database error."
            ) from exc
        return entry

    def record_fee(
        self,
        wallet_id: uuid.UUID,
        payment_id: uuid.UUID,
        description: str | None = None,
    ) -> LedgerEntry | None:
        """Debit payment.service_fee from Held for a completed payment (ID-10).

        Returns ``None`` when ``payment.service_fee == 0.00`` so no zero-value
        ledger entry is ever created.
        """
        try:
            with self._session.begin_nested():
                payment = self._lock_payment(payment_id)
                wallet = self._lock_wallet(wallet_id)

                if wallet.user_id != payment.customer_id:
                    raise OwnershipMismatchError(
                        f"Wallet {wallet_id} does not belong to customer of payment {payment_id}."
                    )
                if payment.current_state != PaymentState.COMPLETED.value:
                    raise InvalidOperationStateError(
                        f"Cannot record fee for payment {payment_id} in state '{payment.current_state}'."
                    )
                self._ensure_not_recorded(
                    payment_id,
                    EntryType.FEE,
                    message=f"Fee has already been recorded for payment {payment_id}.",
                )
                if self._has_entry(payment_id, EntryType.RELEASE):
                    raise InvalidOperationStateError(
                        f"Cannot record fee for payment {payment_id} after funds were released."
                    )

                if payment.service_fee < _ZERO:
                    raise InvalidAmountError("Service fee cannot be negative.")
                if payment.service_fee == _ZERO:
                    return None

                held_amount = self._get_exact_held_amount(wallet.wallet_id, payment.payment_id)
                fee_amount = _validate_positive_amount(payment.service_fee)
                if fee_amount > held_amount:
                    raise InvalidOperationStateError(
                        f"Service fee {fee_amount} exceeds held amount {held_amount} for payment {payment_id}."
                    )
                if wallet.held_balance < fee_amount:
                    raise InsufficientHeldBalanceError(
                        f"Wallet {wallet_id} has insufficient held balance for fee {fee_amount}."
                    )

                entry = self._apply_entry(
                    wallet,
                    entry_type=EntryType.FEE,
                    amount=fee_amount,
                    bucket=BalanceBucket.HELD,
                    direction=EntryDirection.DEBIT,
                    payment_id=payment.payment_id,
                    description=description,
                )
                self._session.flush()
        except WalletError:
            raise
        except SQLAlchemyError as exc:
            raise WalletError("Failed to record fee due to a database error.") from exc
        return entry

    def credit_agent_commission(
        self,
        wallet_id: uuid.UUID,
        payment_id: uuid.UUID,
        description: str | None = None,
    ) -> LedgerEntry | None:
        """Credit 40% of payment.service_fee to the agent's Available balance (ID-01, ID-10).

        Returns ``None`` when the computed commission is ``0.00`` (e.g., zero-fee
        promotional payment) so no zero-value ledger entry is ever created.
        Does not debit any platform wallet.
        """
        try:
            with self._session.begin_nested():
                payment = self._lock_payment(payment_id)
                wallet = self._lock_wallet(wallet_id)

                if payment.agent_id is None:
                    raise InvalidOperationStateError(
                        f"Payment {payment_id} is not an agent-assisted payment."
                    )
                if payment.current_state != PaymentState.COMPLETED.value:
                    raise InvalidOperationStateError(
                        f"Cannot credit commission for payment {payment_id} in state '{payment.current_state}'."
                    )
                if wallet.user_id != payment.agent_id:
                    raise OwnershipMismatchError(
                        f"Wallet {wallet_id} does not belong to the agent of payment {payment_id}."
                    )
                self._ensure_not_recorded(
                    payment_id,
                    EntryType.COMMISSION,
                    message=f"Commission has already been credited for payment {payment_id}.",
                )
                self._ensure_commission_prerequisites(payment)

                if payment.service_fee < _ZERO:
                    raise InvalidAmountError("Service fee cannot be negative.")
                if payment.service_fee == _ZERO:
                    return None

                commission = _calculate_commission(payment.service_fee)
                if commission <= _ZERO:
                    return None

                entry = self._apply_entry(
                    wallet,
                    entry_type=EntryType.COMMISSION,
                    amount=commission,
                    bucket=BalanceBucket.AVAILABLE,
                    direction=EntryDirection.CREDIT,
                    payment_id=payment.payment_id,
                    description=description,
                )
                self._session.flush()
        except WalletError:
            raise
        except SQLAlchemyError as exc:
            raise WalletError(
                "Failed to credit agent commission due to a database error."
            ) from exc
        return entry

    def settle_completed_payment(
        self,
        customer_wallet_id: uuid.UUID,
        payment_id: uuid.UUID,
        *,
        agent_wallet_id: uuid.UUID | None = None,
        description: str | None = None,
    ) -> PaymentSettlementResult:
        """Atomically record FinalCharge, optional Fee, and optional agent Commission.

        Runs inside a single ``session.begin_nested()`` savepoint without calling
        ``session.commit()`` so a failure in any leg rolls back all three movements
        and leaves the caller's outer transaction clean. Locks ``Payment`` first,
        then locks involved ``Wallet`` rows in ascending UUID order.
        """
        try:
            with self._session.begin_nested():
                payment = self._lock_payment(payment_id)

                if payment.agent_id is None and agent_wallet_id is not None:
                    raise InvalidOperationStateError(
                        f"Payment {payment_id} is not an agent-assisted payment."
                    )
                if payment.agent_id is not None and agent_wallet_id is None:
                    raise InvalidOperationStateError(
                        f"Agent wallet is required to settle agent-assisted payment {payment_id}."
                    )

                wallet_ids = (
                    (customer_wallet_id, agent_wallet_id)
                    if agent_wallet_id is not None
                    else (customer_wallet_id,)
                )
                locked_wallets = self._lock_wallets(*wallet_ids)
                customer_wallet = locked_wallets[customer_wallet_id]
                agent_wallet = (
                    locked_wallets[agent_wallet_id]
                    if agent_wallet_id is not None
                    else None
                )

                if customer_wallet.user_id != payment.customer_id:
                    raise OwnershipMismatchError(
                        f"Wallet {customer_wallet_id} does not belong to customer of payment {payment_id}."
                    )
                if agent_wallet is not None and agent_wallet.user_id != payment.agent_id:
                    raise OwnershipMismatchError(
                        f"Wallet {agent_wallet_id} does not belong to the agent of payment {payment_id}."
                    )
                if payment.current_state != PaymentState.COMPLETED.value:
                    raise InvalidOperationStateError(
                        f"Cannot settle payment {payment_id} in state '{payment.current_state}'."
                    )
                if self._has_entry(payment_id, EntryType.RELEASE):
                    raise InvalidOperationStateError(
                        f"Cannot settle payment {payment_id} after funds were released."
                    )
                self._ensure_not_recorded(
                    payment_id,
                    EntryType.FINAL_CHARGE,
                    message=f"FinalCharge has already been recorded for payment {payment_id}.",
                )
                self._ensure_not_recorded(
                    payment_id,
                    EntryType.FEE,
                    message=f"Fee has already been recorded for payment {payment_id}.",
                )
                self._ensure_not_recorded(
                    payment_id,
                    EntryType.COMMISSION,
                    message=f"Commission has already been credited for payment {payment_id}.",
                )

                if payment.service_fee < _ZERO:
                    raise InvalidAmountError("Service fee cannot be negative.")

                held_amount = self._get_exact_held_amount(
                    customer_wallet.wallet_id, payment.payment_id
                )
                bill_amount = _validate_positive_amount(payment.bill_amount)
                fee_amount = (
                    _validate_positive_amount(payment.service_fee)
                    if payment.service_fee > _ZERO
                    else _ZERO
                )
                total_required = bill_amount + fee_amount
                if total_required > held_amount:
                    raise InvalidOperationStateError(
                        f"Settlement total {total_required} exceeds held amount {held_amount} "
                        f"for payment {payment_id}."
                    )
                if customer_wallet.held_balance < total_required:
                    raise InsufficientHeldBalanceError(
                        f"Wallet {customer_wallet_id} has insufficient held balance "
                        f"to settle {total_required}."
                    )

                final_charge_entry = self._apply_entry(
                    customer_wallet,
                    entry_type=EntryType.FINAL_CHARGE,
                    amount=bill_amount,
                    bucket=BalanceBucket.HELD,
                    direction=EntryDirection.DEBIT,
                    payment_id=payment.payment_id,
                    description=description,
                )

                fee_entry: LedgerEntry | None = None
                if fee_amount > _ZERO:
                    fee_entry = self._apply_entry(
                        customer_wallet,
                        entry_type=EntryType.FEE,
                        amount=fee_amount,
                        bucket=BalanceBucket.HELD,
                        direction=EntryDirection.DEBIT,
                        payment_id=payment.payment_id,
                        description=description,
                    )

                commission_entry: LedgerEntry | None = None
                if agent_wallet is not None and fee_amount > _ZERO:
                    commission = _calculate_commission(fee_amount)
                    if commission > _ZERO:
                        commission_entry = self._apply_entry(
                            agent_wallet,
                            entry_type=EntryType.COMMISSION,
                            amount=commission,
                            bucket=BalanceBucket.AVAILABLE,
                            direction=EntryDirection.CREDIT,
                            payment_id=payment.payment_id,
                            description=description,
                        )

                self._session.flush()
        except WalletError:
            raise
        except SQLAlchemyError as exc:
            raise WalletError(
                "Failed to settle completed payment due to a database error."
            ) from exc

        return PaymentSettlementResult(
            final_charge=final_charge_entry,
            fee=fee_entry,
            commission=commission_entry,
        )

    def record_refund(
        self,
        wallet_id: uuid.UUID,
        payment_id: uuid.UUID,
        amount: Decimal,
        *,
        refund_request_id: uuid.UUID,
        description: str | None = None,
    ) -> LedgerEntry:
        """Credit a customer's Available balance for an approved bill-only refund.

        The caller owns the outer transaction. Payment is locked before Wallet,
        matching the global lock order used by the other ledger operations. The
        refund request UUID is embedded in the description as an idempotency key.
        Service fees and agent commissions are deliberately not reversed.
        """
        validated_amount = _validate_positive_amount(amount)
        marker = f"Refund request {refund_request_id}"
        try:
            with self._session.begin_nested():
                payment = self._lock_payment(payment_id)
                wallet = self._lock_wallet(wallet_id)

                if payment.current_state != PaymentState.COMPLETED.value:
                    raise InvalidOperationStateError(
                        f"Cannot refund payment {payment_id} in state '{payment.current_state}'."
                    )
                if wallet.user_id != payment.customer_id:
                    raise OwnershipMismatchError(
                        f"Wallet {wallet_id} does not belong to customer of payment {payment_id}."
                    )
                if not self._has_entry(payment_id, EntryType.FINAL_CHARGE):
                    raise InvalidOperationStateError(
                        f"Cannot refund payment {payment_id} before its bill principal was charged."
                    )

                duplicate = self._session.scalar(
                    select(LedgerEntry.entry_id).where(
                        LedgerEntry.payment_id == payment_id,
                        LedgerEntry.entry_type == EntryType.REFUND.value,
                        LedgerEntry.description == marker,
                    ).limit(1)
                )
                if duplicate is not None:
                    raise DuplicateOperationError(
                        f"Refund request {refund_request_id} was already recorded."
                    )

                refunded_total = self._session.scalar(
                    select(func.coalesce(func.sum(LedgerEntry.amount), _ZERO)).where(
                        LedgerEntry.payment_id == payment_id,
                        LedgerEntry.entry_type == EntryType.REFUND.value,
                    )
                )
                if Decimal(refunded_total or _ZERO) + validated_amount > payment.bill_amount:
                    raise InvalidOperationStateError(
                        "Total refunds cannot exceed the original bill amount; service fees are non-refundable."
                    )

                entry = self._apply_entry(
                    wallet,
                    entry_type=EntryType.REFUND,
                    amount=validated_amount,
                    bucket=BalanceBucket.AVAILABLE,
                    direction=EntryDirection.CREDIT,
                    payment_id=payment_id,
                    description=(description or marker)[:255],
                )
                self._session.flush()
        except WalletError:
            raise
        except SQLAlchemyError as exc:
            raise WalletError("Failed to record refund due to a database error.") from exc
        return entry

    def list_entries(self, wallet_id: uuid.UUID) -> list[LedgerEntry]:
        """Return all ledger entries for a wallet ordered chronologically."""
        wallet_exists = self._session.scalar(
            select(Wallet.wallet_id).where(Wallet.wallet_id == wallet_id)
        )
        if wallet_exists is None:
            raise WalletNotFoundError(f"Wallet {wallet_id} was not found.")
        return list(
            self._session.scalars(
                select(LedgerEntry)
                .where(LedgerEntry.wallet_id == wallet_id)
                .order_by(LedgerEntry.created_at.asc(), LedgerEntry.entry_id.asc())
            ).all()
        )
