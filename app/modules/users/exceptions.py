class UserError(Exception):
    """Base domain exception for user operations."""


class UserNotFoundError(UserError):
    """Raised when the requested user does not exist."""


class EmailAlreadyRegisteredError(UserError):
    """Raised when attempting to register with an already registered email."""


class PhoneAlreadyRegisteredError(UserError):
    """Raised when attempting to register or update with an existing phone number."""


class InvalidCredentialsError(UserError):
    """Raised when authentication fails due to unknown email or wrong password."""


class BlockedAccountError(UserError):
    """Raised when a blocked account attempts to authenticate."""


class InvalidUserOperationError(UserError):
    """Raised when a user operation violates business or input constraints."""


class PasswordHasherNotConfiguredError(UserError):
    """Raised when password hashing or verification is requested without a hasher."""
