"""failure_rate_spike reads the checkout attempts billing really stores, not event names nothing writes."""
from datetime import timedelta
from types import SimpleNamespace

import pytest

from api.services.billing.billingMetricsService import BillingMetricsService
from api.services.billing.manualBillingRecoveryService import ManualBillingRecoveryService
from test.test_manual_billing_runtime import NOW, USER, database, seed_payment, sqlTransaction


class _EmptyClient:
    """Supabase stand-in: the other metrics have nothing to count."""
    data, count = [], 0

    def __getattr__(self, _name):
        return lambda *args, **kwargs: self


@pytest.fixture
def billing(database):
    repository, path = database
    made = []

    def attempt(status=None, reason=None):
        """One checkout; ``status`` is what Razorpay lists for its payment (None: checkout closed, nothing tried)."""
        name = f"checkout-{len(made)}"
        made.append(name)
        evidence = seed_payment(database, invoice=name, order=name)
        payment = {"id": f"pay-{name}", "order_id": name, "amount": 3000, "currency": "INR",
                   "status": status, "error_reason": reason}
        provider = SimpleNamespace(order=SimpleNamespace(
            fetch=lambda orderId: {"id": orderId, "amount": 3000, "currency": "INR", "status": "attempted"},
            payments=lambda orderId, params: {"items": [payment] if status else []}))
        ManualBillingRecoveryService(repository, provider, {}).recoverAttempt(
            repository.attemptById(USER, evidence.attemptId))
        return evidence.attemptId

    def setStatus(attemptId, status):
        with sqlTransaction(path) as db:
            db.execute("UPDATE billing_events SET payment_status=? WHERE id=?", (status, attemptId))

    def spike(now=NOW):
        service = BillingMetricsService(
            client=_EmptyClient(), manualRepository=repository, now=lambda: now,
            notificationRepository=SimpleNamespace(collectHealth=lambda _now: {}))
        return [alert for alert in service.evaluateAlerts() if alert["alertType"] == "failure_rate_spike"]

    return SimpleNamespace(attempt=attempt, setStatus=setStatus, spike=spike, repository=repository)


def _paid(billing, count):
    for _ in range(count):
        billing.setStatus(billing.attempt(), "captured")


def test_declined_payments_above_the_limit_raise_the_alert(billing):
    _paid(billing, 2)
    for _ in range(3):
        billing.attempt("failed", "card_declined")

    alerts = billing.spike()

    assert [(alert["severity"], alert["actualValue"]) for alert in alerts] == [("HIGH", 0.6)]


def test_declined_payments_below_the_limit_raise_nothing(billing):
    _paid(billing, 8)
    for _ in range(3):
        billing.attempt("failed", "card_declined")

    assert billing.spike() == []


def test_no_attempts_raise_nothing(billing):
    assert billing.spike() == []


def test_one_or_two_failures_raise_nothing_even_at_a_full_failure_rate(billing):
    billing.attempt("failed", "card_declined")
    billing.attempt("failed", "card_declined")

    assert billing.spike() == []


@pytest.mark.parametrize("status,reason", [
    (None, None), ("created", None), ("failed", "payment_cancelled"), ("failed", "payment_timed_out"),
])
def test_customer_walking_away_is_not_a_failure(billing, status, reason):
    for _ in range(4):
        billing.attempt(status, reason)

    assert billing.spike() == []


def test_declined_then_paid_checkout_is_not_a_failure(billing):
    for _ in range(4):
        billing.setStatus(billing.attempt("failed", "card_declined"), "captured")

    assert billing.spike() == []


def test_checkouts_razorpay_refused_to_open_are_failures(billing, database):
    _, path = database
    for _ in range(3):
        attemptId = billing.attempt()
        with sqlTransaction(path) as db:
            db.execute("UPDATE billing_events SET provider_order_id=NULL WHERE id=?", (attemptId,))
        assert billing.repository.closeUncreatedOrder(attemptId, providerRejected=True)

    assert [alert["actualValue"] for alert in billing.spike()] == [1.0]


def test_attempts_before_the_window_are_left_out(billing):
    for _ in range(3):
        billing.attempt("failed", "card_declined")

    assert billing.spike(now=NOW + timedelta(hours=25)) == []
