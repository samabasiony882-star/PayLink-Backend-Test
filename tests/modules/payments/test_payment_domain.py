from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.modules.payments.services import ALLOWED_TRANSITIONS, PaymentService
from app.modules.payments.models import PaymentState
from app.modules.payments.exceptions import InvalidPaymentTransitionError


def test_state_machine_allows_expected_paths():
    assert PaymentState.FUNDS_HELD.value in ALLOWED_TRANSITIONS[PaymentState.INITIATED.value]
    assert PaymentState.UNKNOWN.value in ALLOWED_TRANSITIONS[PaymentState.SENT_TO_BILLER.value]
    assert PaymentState.COMPLETED.value in ALLOWED_TRANSITIONS[PaymentState.UNKNOWN.value]
    assert ALLOWED_TRANSITIONS[PaymentState.COMPLETED.value] == {PaymentState.REFUNDED.value}

@pytest.mark.parametrize(("category", "amount", "expected"), [
    ("Electricity", "100", "2.50"), ("Water", "80", "2.50"),
    ("Mobile", "100", "1.50"), ("Mobile", "20", "1.00"),
    ("Internet", "200", "2.00"), ("Internet", "201", "4.00"),
])
def test_fee_calculation(category, amount, expected):
    service = PaymentService.__new__(PaymentService)
    assert service._fee(category, Decimal(amount)) == Decimal(expected)
