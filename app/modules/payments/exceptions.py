class PaymentError(Exception):
    """Base payment domain error."""

class PaymentNotFoundError(PaymentError): pass
class PaymentValidationError(PaymentError): pass
class IdempotencyConflictError(PaymentError): pass
class InvalidPaymentTransitionError(PaymentError): pass
class PaymentLimitError(PaymentError): pass
class VelocityLimitExceededError(PaymentLimitError): pass
class BillerUnavailableError(PaymentError): pass
