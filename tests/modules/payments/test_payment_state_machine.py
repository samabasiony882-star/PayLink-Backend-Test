from app.modules.payments.models import PaymentState
from app.modules.payments.services import ALLOWED_TRANSITIONS


def test_state_machine_has_expected_terminal_states():
    assert ALLOWED_TRANSITIONS[PaymentState.INITIATED.value] == {
        PaymentState.FUNDS_HELD.value, PaymentState.REJECTED.value
    }
assert ALLOWED_TRANSITIONS[PaymentState.COMPLETED.value] == {PaymentState.REFUNDED.value}
assert not ALLOWED_TRANSITIONS[PaymentState.REJECTED.value]
assert not ALLOWED_TRANSITIONS[PaymentState.REFUNDED.value]


def test_unknown_can_resolve_to_completed_or_failed():
    assert ALLOWED_TRANSITIONS[PaymentState.UNKNOWN.value] == {
        PaymentState.COMPLETED.value, PaymentState.FAILED.value
    }
