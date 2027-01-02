"""
reconciliationTask.py

Periodic reconciliation scheduler for billing event payment attempts that remain
in unresolved states (created, pending_provider_ack, authorized).

Runs every 15 minutes via Celery Beat. For each stale attempt,
queries Razorpay for the authoritative payment/order status and
finalizes the attempt row idempotently (captured, failed, expired).

After the stale-attempt sweep, generates a reconciliation anomaly
report covering provider-vs-internal mismatches and webhook
processing anomalies, logging summary metrics for observability.
"""

__version__ = "1.0.0"
__author__ = "Rohit Mishra"
__all__ = ["ReconciliationTask"]

from api.commons import client
from utils.logger import logger
from utils.slackAlert import JOBS, PAYMENTS, postSlackAlert, resolveSlackAlert
import razorpay
import datetime
import os

_STALE_THRESHOLD_MINUTES = 30
_BATCH_LIMIT = 50




class ReconciliationTask:
    """
    Reconciliation scheduler that finalizes stale billing event payment attempts by
    querying the Razorpay API for authoritative payment/order status.
    """

    def __init__(self):
        self.client = client
        self.razorpayClient = razorpay.Client(
            auth=(
                os.environ.get("RAZORPAY_KEY_ID", ""),
                os.environ.get("RAZORPAY_KEY_SECRET", ""),
            )
        )

    def execute(self) -> dict:
        """
        Run a reconciliation sweep and generate an anomaly report.

        Returns:
            dict: Counts of resolved attempts, errors, and anomaly summary.
        """
        logger.info("Reconciliation task started")
        from api.services.billing.manualBillingRepository import getManualBillingRepository
        from api.services.billing.manualBillingRecoveryService import ManualBillingRecoveryService
        manualResults = ManualBillingRecoveryService(getManualBillingRepository(), self.razorpayClient).execute()
        from api.services.billing.purchaseCheckoutRepository import getPurchaseCheckoutRepository
        from api.services.billing.paymentOperationWorker import PaymentOperationWorker
        paymentOperationResults = PaymentOperationWorker(getPurchaseCheckoutRepository(),self.razorpayClient).execute()
        # After provider recovery, so captures are settled before lapsed checkouts close.
        checkoutExpiry = getManualBillingRepository().expireStaleCheckouts()
        from api.services.credits.manualCreditRepository import ManualCreditRepository
        usageResults = ManualCreditRepository().recoverUsage()
        results = self._reconcileStaleAttempts()
        anomalySummary = self._generateAnomalyReport()
        logger.info(
            f"Reconciliation task completed: {results['resolved']} resolved, "
            f"{results['errors']} errors, "
            f"{anomalySummary['totalAnomalies']} anomalies detected"
        )
        return {**results, "manualResults":manualResults, "paymentOperationResults":paymentOperationResults, "checkoutExpiry":checkoutExpiry, "usageResults":usageResults, "anomalySummary": anomalySummary}

    def _reconcileStaleAttempts(self) -> dict:
        """
        Fetch stale pending attempts older than the threshold and resolve
        each by querying the Razorpay API.

        Returns:
            dict: Counts of resolved and errored attempts.
        """
        now = datetime.datetime.now(datetime.timezone.utc)
        cutoff = (now - datetime.timedelta(minutes=_STALE_THRESHOLD_MINUTES)).isoformat()

        staleAttempts = (
            self.client.table("billing_events")
            .select("id, provider_payment_id, provider_order_id, user_id, payment_status, payment_attempt_type, metadata_json")
            .eq("event_category", "payment_attempt")
            .in_("payment_status", ["created", "pending_provider_ack", "authorized"])
            .lte("attempted_at", cutoff)
            .limit(_BATCH_LIMIT)
            .execute()
            .data
        )

        if not staleAttempts:
            logger.info("No stale payment attempts to reconcile")
            return {"resolved": 0, "errors": 0}

        resolved = 0
        errors = 0

        for attempt in staleAttempts:
            if (attempt.get('payment_attempt_type') == 'authenticated_checkout'
                    or (attempt.get('metadata_json') or {}).get('manualBilling')):
                # Manual money belongs to the transactional recovery/finalizer.
                continue
            attemptId = attempt["id"]
            try:
                finalStatus = self._resolveAttempt(attempt)
                if finalStatus:
                    updateData = {
                        "event_status": finalStatus,
                        "payment_status": finalStatus,
                        "completed_at": now.isoformat(),
                    }
                    self.client.table("billing_events").update(
                        updateData
                    ).eq("id", attemptId).execute()
                    resolved += 1
                    logger.info(
                        f"Reconciled attempt {attemptId} for user "
                        f"{attempt['user_id']} -> {finalStatus}"
                    )
            except Exception as e:
                logger.error(f"Reconciliation failed for attempt {attemptId}: {e}")
                errors += 1

        return {"resolved": resolved, "errors": errors}

    def _resolveAttempt(self, attempt: dict) -> str | None:
        """
        Query Razorpay to determine the terminal status of a payment attempt.

        Checks by provider_payment_id first, falls back to provider_order_id.

        Args:
            attempt (dict): The billing event payment-attempt row.

        Returns:
            str | None: The resolved status (captured/failed/expired) or None
            if status cannot be determined yet.
        """
        paymentId = attempt.get("provider_payment_id")
        if paymentId:
            return self._resolveByPaymentId(paymentId)

        orderId = attempt.get("provider_order_id")
        if orderId:
            return self._resolveByOrderId(orderId)

        if attempt.get("payment_status") == "created":
            return "failed"

        return None

    def _resolveByPaymentId(self, paymentId: str) -> str | None:
        """
        Fetch payment status from Razorpay by payment ID.

        Args:
            paymentId (str): Razorpay payment ID.

        Returns:
            str | None: Mapped terminal status or None if still pending.
        """
        try:
            payment = self.razorpayClient.payment.fetch(paymentId)
            return self._mapPaymentStatus(payment.get("status", ""))
        except Exception as e:
            logger.warning(f"Failed to fetch payment {paymentId} for reconciliation: {e}")
            return None

    def _resolveByOrderId(self, orderId: str) -> str | None:
        """
        Fetch order from Razorpay and check its payment status.

        Args:
            orderId (str): Razorpay order ID.

        Returns:
            str | None: Mapped terminal status or None if still pending.
        """
        try:
            order = self.razorpayClient.order.fetch(orderId)
            orderStatus = order.get("status", "")
            if orderStatus == "paid":
                return "captured"
            if orderStatus in ("expired", "cancelled"):
                return orderStatus
            payments = self.razorpayClient.order.payments(orderId)
            if not payments or not payments.get("items"):
                return None
            for payment in payments["items"]:
                mapped = self._mapPaymentStatus(payment.get("status", ""))
                if mapped:
                    return mapped
            return None
        except Exception as e:
            logger.warning(f"Failed to fetch order {orderId} for reconciliation: {e}")
            return None

    @staticmethod
    def _mapPaymentStatus(razorpayStatus: str) -> str | None:
        """
        Map a Razorpay payment status to a billing event payment status.

        Args:
            razorpayStatus (str): The Razorpay payment status string.

        Returns:
            str | None: Mapped status or None if the payment is not terminal.
        """
        statusMap = {
            "captured": "captured",
            "failed": "failed",
            "expired": "expired",
            "refunded": "captured",
        }
        return statusMap.get(razorpayStatus)

    def _generateAnomalyReport(self) -> dict:
        """
        Generate and log a reconciliation anomaly report using the
        ReconciliationService.

        Returns:
            dict: Summary counts of detected anomalies.
        """
        try:
            from api.services.billing.reconciliationService import ReconciliationService
            service = ReconciliationService()
            report = service.generateReport()
            summary = report.get("summary", {})
        except Exception as e:
            logger.error(f"Anomaly report generation failed: {e}")
            postSlackAlert(
                "reconciliation:reportFailed",
                JOBS,
                f"The reconciliation anomaly report failed ({type(e).__name__}), so payment "
                "anomalies are not being checked. Details in the Railway logs.",
            )
            return {"totalAnomalies": 0, "error": str(e)}

        resolveSlackAlert("reconciliation:reportFailed")
        if summary.get("totalAnomalies", 0) > 0:
            logger.warning(f"Reconciliation anomalies detected: {summary}")
            postSlackAlert(
                "reconciliation:anomalies",
                PAYMENTS,
                f"Reconciliation found {summary['totalAnomalies']} payment anomalies. "
                "Details in billing_events (reconciliation.anomaly_report) and the Railway logs.",
            )
            try:
                # No user: billing_events.user_id references Users, and this row belongs to no one.
                self.client.table("billing_events").insert({
                    "user_id": None,
                    "event_category": "reconciliation",
                    "event_type": "reconciliation.anomaly_report",
                    "event_status": "ANOMALIES_DETECTED",
                    "metadata_json": summary,
                }).execute()
            except Exception as e:
                logger.error(f"Saving the reconciliation anomaly report failed: {e}")
        else:
            resolveSlackAlert("reconciliation:anomalies")

        return summary
