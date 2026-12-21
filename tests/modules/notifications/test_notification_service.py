"""Service-level tests. All delivery uses MOCK providers: 'Delivered' here means
a simulated delivery, never a real SMS/email/push."""

import ast
import inspect
import json
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest

from app.modules.notifications import services as services_module
from app.modules.notifications.exceptions import (
    InvalidNotificationChannelError,
    InvalidNotificationPayloadError,
    InvalidNotificationQueryError,
    InvalidNotificationStatusTransitionError,
    NotificationNotFoundError,
    NotificationPaymentNotFoundError,
    NotificationProviderNotConfiguredError,
    NotificationUserNotFoundError,
)
from app.modules.notifications.models import (
    Notification,
    NotificationChannel,
    NotificationStatus,
)
from app.modules.notifications.providers import (
    MockNotificationProvider,
    NotificationProviderRegistry,
)
from app.modules.notifications.services import (
    ALLOWED_TRANSITIONS,
    NotificationService,
    validate_status_transition,
)

SMS = NotificationChannel.SMS
S = NotificationStatus


@pytest.fixture
def base(user, payment):
    return dict(
        user_id=user.user_id,
        payment_id=payment.payment_id,
        channel=SMS,
        template_code="PAYMENT_COMPLETED",
        payload={"amount": "102.50"},
    )


def _svc_with(mocks, make_service, channel=SMS, *, service_kwargs=None, **provider_kwargs):
    mocks[channel] = MockNotificationProvider(channel, **provider_kwargs)
    return make_service(**(service_kwargs or {})), mocks[channel]


# ------------------------------------------------------------------ creation

def test_create_persists_pending_notification(create, session, user, payment):
    n = create()
    assert isinstance(n.notification_id, uuid.UUID)
    assert n.user_id == user.user_id and n.payment_id == payment.payment_id
    assert n.status == S.PENDING.value
    assert n.retry_count == 0
    assert n.last_attempt_at is None
    assert n.created_at is not None
    assert json.loads(n.payload) == {"amount": "102.50"}
    assert session.get(Notification, n.notification_id) is n


@pytest.mark.parametrize("channel", list(NotificationChannel))
def test_create_supports_every_channel(create, channel):
    assert create(channel=channel).channel == channel.value


@pytest.mark.parametrize("raw", ["SMS", "Email", "Push"])
def test_create_accepts_channel_given_as_string(create, raw):
    assert create(channel=raw).channel == raw


@pytest.mark.parametrize("bad", ["Telegram", "sms", "EMAIL", "", None, 5])
def test_create_rejects_invalid_channel(create, session, bad):
    with pytest.raises(InvalidNotificationChannelError):
        create(channel=bad)
    assert session.query(Notification).count() == 0


@pytest.mark.parametrize(
    "bad",
    [None, {}, "text", [1, 2], {1: "a"}, {"x": object()}, {"x": float("nan")}, {"x": {"y": {1, 2}}}],
)
def test_create_rejects_invalid_payload(create, bad):
    with pytest.raises(InvalidNotificationPayloadError):
        create(payload=bad)


def test_create_rejects_oversized_payload(make_service, base):
    svc = make_service(max_payload_chars=20)
    with pytest.raises(InvalidNotificationPayloadError):
        svc.create_notification(**{**base, "payload": {"k": "v" * 50}})


@pytest.mark.parametrize("bad", ["", "   ", None, "x" * 101])
def test_create_rejects_invalid_template_code(create, bad):
    with pytest.raises(InvalidNotificationPayloadError):
        create(template_code=bad)


def test_create_strips_template_code(create):
    assert create(template_code="  PAYMENT_FAILED ").template_code == "PAYMENT_FAILED"


def test_create_requires_existing_user(create):
    with pytest.raises(NotificationUserNotFoundError):
        create(user_id=uuid.uuid4())


def test_create_requires_existing_payment(create):
    with pytest.raises(NotificationPaymentNotFoundError):
        create(payment_id=uuid.uuid4())


def test_get_notification_not_found(service):
    with pytest.raises(NotificationNotFoundError):
        service.get_notification(uuid.uuid4())


# ------------------------------------------------------------------- delivery

@pytest.mark.parametrize("channel", list(NotificationChannel))
def test_successful_mock_delivery_is_flagged_as_simulated(service, create, mocks, channel):
    n = create(channel=channel)
    outcome = service.deliver(n.notification_id)

    assert n.status == S.DELIVERED.value
    assert n.retry_count == 0
    assert n.last_attempt_at is not None
    assert outcome.attempted and outcome.success
    assert outcome.simulated is True
    assert outcome.provider_name == f"mock-{channel.value.lower()}"
    assert "SIMULATED" in outcome.note and "no real" in outcome.note
    assert len(mocks[channel].sent) == 1
    sent = mocks[channel].sent[0]
    assert sent.notification_id == n.notification_id
    assert sent.payload == {"amount": "102.50"}


def test_failed_delivery_marks_failed_and_records_attempt(make_service, mocks, base):
    svc, provider = _svc_with(mocks, make_service, always_fail=True)
    n = svc.create_notification(**base)
    outcome = svc.deliver(n.notification_id)

    assert n.status == S.FAILED.value
    assert n.retry_count == 0  # the first attempt is not a retry
    assert n.last_attempt_at is not None
    assert outcome.success is False and outcome.simulated is True and outcome.error
    assert provider.calls == 1


def test_provider_exception_is_treated_as_failed_attempt(make_service, mocks, base):
    svc, _ = _svc_with(mocks, make_service, raise_error=True)
    n = svc.create_notification(**base)
    outcome = svc.deliver(n.notification_id)
    assert n.status == S.FAILED.value
    assert "RuntimeError" in outcome.error
    assert outcome.simulated is True


def test_missing_provider_raises_and_leaves_notification_untouched(session, base):
    svc = NotificationService(session, NotificationProviderRegistry([]))
    n = svc.create_notification(**base)
    with pytest.raises(NotificationProviderNotConfiguredError):
        svc.deliver(n.notification_id)
    assert n.status == S.PENDING.value
    assert n.retry_count == 0 and n.last_attempt_at is None


def test_deliver_unknown_notification(service):
    with pytest.raises(NotificationNotFoundError):
        service.deliver(uuid.uuid4())


@pytest.mark.parametrize("final", [S.DELIVERED, S.FAILED, S.UNDELIVERED])
def test_deliver_rejects_non_pending(service, create, final):
    n = create()
    n.status = final.value
    with pytest.raises(InvalidNotificationStatusTransitionError):
        service.deliver(n.notification_id)


def test_send_notification_creates_and_delivers(service, base, mocks):
    outcome = service.send_notification(**base)
    assert outcome.notification.status == S.DELIVERED.value
    assert len(mocks[SMS].sent) == 1


def test_notification_failure_never_touches_payment(make_service, mocks, base, payment):
    svc, _ = _svc_with(mocks, make_service, always_fail=True, service_kwargs={"max_retries": 1})
    state_before, total_before = payment.current_state, payment.total_amount
    n = svc.create_notification(**base)
    svc.deliver(n.notification_id)
    svc.retry(n.notification_id)
    assert n.status == S.UNDELIVERED.value
    assert (payment.current_state, payment.total_amount) == (state_before, total_before)


# ---------------------------------------------------------------------- retry

def test_retry_success_updates_count_and_delivers(make_service, mocks, base):
    svc, provider = _svc_with(mocks, make_service, fail_first=1)
    n = svc.create_notification(**base)
    svc.deliver(n.notification_id)
    assert n.status == S.FAILED.value

    outcome = svc.retry(n.notification_id)
    assert n.status == S.DELIVERED.value
    assert n.retry_count == 1
    assert outcome.success and provider.calls == 2


def test_no_retry_after_delivered(make_service, mocks, base):
    svc, provider = _svc_with(mocks, make_service, fail_first=1)
    n = svc.create_notification(**base)
    svc.deliver(n.notification_id)
    svc.retry(n.notification_id)
    with pytest.raises(InvalidNotificationStatusTransitionError):
        svc.retry(n.notification_id)
    assert provider.calls == 2


def test_default_maximum_is_three_retries_then_undelivered(make_service, mocks, base):
    svc, provider = _svc_with(mocks, make_service, always_fail=True)
    n = svc.create_notification(**base)

    svc.deliver(n.notification_id)
    seen = [(n.status, n.retry_count)]
    for _ in range(3):
        svc.retry(n.notification_id)
        seen.append((n.status, n.retry_count))

    assert seen == [
        ("Failed", 0),
        ("Failed", 1),
        ("Failed", 2),
        ("Undelivered", 3),
    ]
    assert provider.calls == 4  # 1 attempt + 3 retries
    with pytest.raises(InvalidNotificationStatusTransitionError):
        svc.retry(n.notification_id)
    assert provider.calls == 4


def test_max_retries_is_configurable(make_service, mocks, base):
    svc, provider = _svc_with(mocks, make_service, always_fail=True, service_kwargs={"max_retries": 1})
    n = svc.create_notification(**base)
    svc.deliver(n.notification_id)
    svc.retry(n.notification_id)
    assert (n.status, n.retry_count) == ("Undelivered", 1)
    assert provider.calls == 2


def test_zero_max_retries_first_failure_is_undelivered(make_service, mocks, base):
    svc, _ = _svc_with(mocks, make_service, always_fail=True, service_kwargs={"max_retries": 0})
    n = svc.create_notification(**base)
    svc.deliver(n.notification_id)
    assert (n.status, n.retry_count) == ("Undelivered", 0)


def test_retry_when_limit_already_exhausted_finalizes_without_sending(make_service, mocks, base):
    svc, provider = _svc_with(mocks, make_service, always_fail=True)
    n = svc.create_notification(**base)
    svc.deliver(n.notification_id)
    calls = provider.calls

    strict = make_service(max_retries=0)  # limit lowered after the failure
    outcome = strict.retry(n.notification_id)
    assert n.status == S.UNDELIVERED.value
    assert outcome.attempted is False
    assert provider.calls == calls


def test_retry_requires_failed_status(service, create):
    n = create()  # Pending
    with pytest.raises(InvalidNotificationStatusTransitionError):
        service.retry(n.notification_id)


def test_retry_due_respects_delay(make_service, mocks, base, session):
    now = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
    clock = {"now": now}
    svc, provider = _svc_with(
        mocks, make_service, fail_first=1,
        service_kwargs={"retry_delay": timedelta(minutes=5), "clock": lambda: clock["now"]},
    )
    n = svc.create_notification(**base)
    svc.deliver(n.notification_id)  # fails at `now`

    clock["now"] = now + timedelta(minutes=1)
    assert svc.retry_due_notifications() == []

    clock["now"] = now + timedelta(minutes=6)
    outcomes = svc.retry_due_notifications()
    assert len(outcomes) == 1 and outcomes[0].success
    assert n.status == S.DELIVERED.value
    assert svc.list_retry_due() == []


# ---------------------------------------------------------- status transitions

@pytest.mark.parametrize(
    "current,target",
    [(c, t) for c, targets in ALLOWED_TRANSITIONS.items() for t in targets],
)
def test_allowed_transitions(current, target):
    validate_status_transition(current, target)


@pytest.mark.parametrize(
    "current,target",
    [
        (c, t)
        for c in NotificationStatus
        for t in NotificationStatus
        if t not in ALLOWED_TRANSITIONS[c]
    ],
)
def test_invalid_transitions_rejected(current, target):
    with pytest.raises(InvalidNotificationStatusTransitionError):
        validate_status_transition(current, target)


def test_delivered_and_undelivered_are_terminal():
    assert ALLOWED_TRANSITIONS[S.DELIVERED] == frozenset()
    assert ALLOWED_TRANSITIONS[S.UNDELIVERED] == frozenset()
    with pytest.raises(InvalidNotificationStatusTransitionError):
        validate_status_transition(S.PENDING, S.PENDING)
    with pytest.raises(InvalidNotificationStatusTransitionError):
        validate_status_transition(S.FAILED, S.PENDING)


# -------------------------------------------------------------------- history

def test_history_is_scoped_to_user_and_newest_first(service, session, create, user, other_user, payment):
    base_time = datetime(2026, 12, 1, tzinfo=timezone.utc)
    mine = [create() for _ in range(3)]
    for i, n in enumerate(mine):
        n.created_at = base_time + timedelta(minutes=i)
    theirs = service.create_notification(
        user_id=other_user.user_id, payment_id=payment.payment_id,
        channel=SMS, template_code="T", payload={"a": 1},
    )
    session.flush()

    page = service.list_user_notifications(user.user_id)
    assert page.total == 3
    assert [n.notification_id for n in page.items] == [n.notification_id for n in reversed(mine)]
    assert theirs.notification_id not in {n.notification_id for n in page.items}


def test_history_filters_and_pagination(service, create, user, payment):
    a = create(channel=NotificationChannel.SMS)
    b = create(channel=NotificationChannel.EMAIL)
    create(channel=NotificationChannel.PUSH)
    service.deliver(a.notification_id)

    assert service.list_user_notifications(user.user_id, channel=NotificationChannel.EMAIL).items == [b]
    assert service.list_user_notifications(user.user_id, status=S.DELIVERED).items == [a]
    assert service.list_user_notifications(user.user_id, payment_id=uuid.uuid4()).total == 0

    page = service.list_user_notifications(user.user_id, limit=2, offset=2)
    assert page.total == 3 and len(page.items) == 1


@pytest.mark.parametrize("limit,offset", [(0, 0), (101, 0), (10, -1)])
def test_history_rejects_bad_pagination(service, user, limit, offset):
    with pytest.raises(InvalidNotificationQueryError):
        service.list_user_notifications(user.user_id, limit=limit, offset=offset)


def test_user_cannot_read_another_users_notification(service, create, other_user):
    n = create()
    with pytest.raises(NotificationNotFoundError):
        service.get_user_notification(other_user.user_id, n.notification_id)
    assert service.get_user_notification(n.user_id, n.notification_id) is n


# ------------------------------------------------------ transaction ownership

def test_service_source_never_finalizes_or_rolls_back_transactions():
    tree = ast.parse(inspect.getsource(services_module))
    forbidden = {"commit", "rollback", "close", "begin"}
    called = {
        node.func.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    }
    assert not (called & forbidden)


def test_service_operations_do_not_commit_or_rollback(session, make_service, mocks, base, monkeypatch):
    commit, rollback = Mock(), Mock()
    monkeypatch.setattr(session, "commit", commit)
    monkeypatch.setattr(session, "rollback", rollback)
    mocks[SMS] = MockNotificationProvider(SMS, fail_first=1)
    svc = make_service()

    n = svc.create_notification(**base)
    svc.deliver(n.notification_id)
    svc.retry(n.notification_id)
    svc.list_user_notifications(n.user_id)
    with pytest.raises(NotificationNotFoundError):
        svc.deliver(uuid.uuid4())

    commit.assert_not_called()
    rollback.assert_not_called()


def test_service_flushes_so_work_is_visible_but_caller_can_roll_back(session, service, base):
    n = service.create_notification(**base)
    nid = n.notification_id
    assert n not in session.new  # flushed into the open transaction
    assert session.in_transaction()

    session.rollback()  # caller owns the transaction
    assert session.get(Notification, nid) is None


def test_status_changes_roll_back_with_the_caller(session, service, base):
    n = service.create_notification(**base)
    session.commit()  # caller finalizes creation
    nid = n.notification_id

    service.deliver(nid)
    assert session.get(Notification, nid).status == S.DELIVERED.value
    session.rollback()
    reloaded = session.get(Notification, nid)
    assert reloaded.status == S.PENDING.value and reloaded.last_attempt_at is None
