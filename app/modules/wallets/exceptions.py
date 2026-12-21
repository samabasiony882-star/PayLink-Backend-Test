class WalletError(Exception):
    """Base domain exception for wallet and ledger operations."""


class UserNotFoundError(WalletError):
    """Raised when the referenced user does not exist."""


class WalletNotFoundError(WalletError):
    """Raised when the requested wallet does not exist."""


class WalletAlreadyExistsError(WalletError):
    """Raised when attempting to create a second wallet for a user."""


class PaymentNotFoundError(WalletError):
    """Raised when the referenced payment does not exist."""


class InsufficientAvailableBalanceError(WalletError):
    """Raised when a wallet lacks sufficient available balance."""


class InsufficientHeldBalanceError(WalletError):
    """Raised when a wallet lacks sufficient held balance."""


class InvalidAmountError(WalletError):
    """Raised when a monetary amount is missing, non-Decimal, non-positive, or out of range."""


class DuplicateOperationError(WalletError):
    """Raised when a payment-related ledger operation has already been recorded."""


class OwnershipMismatchError(WalletError):
    """Raised when a wallet does not belong to the payment's customer or agent."""


class InvalidOperationStateError(WalletError):
    """Raised when an operation violates payment state or ledger prerequisite rules."""


class UnsupportedLedgerOperationError(WalletError):
    """Raised when an operation is reserved or not yet supported (e.g., Refund)."""
