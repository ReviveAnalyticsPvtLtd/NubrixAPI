"""Provider observations distinguish an unpaid checkout from unsettled money."""
from datetime import timedelta


def classifyCheckoutProviderOutcome(order, payments, complete):
    if not complete or order.get('status') not in ('created', 'attempted', 'paid'):
        return 'unknown'
    statuses = {payment.get('status') for payment in payments}
    if statuses - {'created', 'authorized', 'captured', 'failed'}:
        return 'unknown'
    if 'captured' in statuses:
        return 'captured'
    if order.get('status') == 'paid':
        return 'unknown'
    if 'authorized' in statuses:
        return 'authorized'
    if 'created' in statuses:
        return 'processing'
    return 'unpaid'


# Razorpay reports a payment the customer walked away from as failed too.
_ABANDONED_REASONS = {'payment_cancelled', 'payment_timed_out', 'payment_collect_request_expired',
    'payment_session_expired'}


def declineReason(snapshot):
    """Why an unpaid Order's payment really failed; None when nothing was tried or the customer walked away."""
    if snapshot.outcome != 'unpaid':
        return None
    return next((reason for reason in (payment.get('error_reason') or 'unknown' for payment in snapshot.payments)
        if reason not in _ABANDONED_REASONS), None)


def mayExpireCheckout(snapshot, now):
    return (snapshot.complete and snapshot.outcome == 'unpaid' and not snapshot.payments
        and timedelta(0) <= now - snapshot.observedAt <= timedelta(seconds=60))
