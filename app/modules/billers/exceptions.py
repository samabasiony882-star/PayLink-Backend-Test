class BillerError(Exception):
    """Base exception for biller catalog operations."""


class BillerNotFoundError(BillerError):
    """Raised when a biller does not exist or is not available."""


class BillerServiceNotFoundError(BillerError):
    """Raised when a biller service does not exist or is not available."""


class DuplicateBillerCodeError(BillerError):
    """Raised when a biller code is already in use (case-insensitive)."""


class InvalidBillerDataError(BillerError):
    """Raised when catalog data violates business rules."""
