"""
billingMetricsTask.py

Periodic billing observability task.

Runs every 30 minutes via Celery Beat. Collects operational metrics
from the billing system and evaluates them against configured alert
thresholds. Triggered alerts are persisted to billing_events for
dashboard visibility.
"""

__version__ = "1.0.0"
__author__ = "Rohit Mishra"
__all__ = ["BillingMetricsTask"]


from utils.logger import logger
from utils.slackAlert import EMAILS, JOBS, PAYMENTS, AlertArea, openSlackAlerts, postSlackAlert, resolveSlackAlert

_PREFIX = "billing:"


def _area(alertType: str) -> AlertArea:
    """The service checks more than payments, and an alert has to say which part is failing."""
    if alertType.startswith("notification_"):
        return EMAILS
    return JOBS if alertType == "expiry_sweep_stale" else PAYMENTS


class BillingMetricsTask:
    """
    Periodic task for billing system health monitoring.

    Collects operational metrics and evaluates alert thresholds
    every run. Alerts are logged to billing_events for
    observability dashboards.
    """

    def execute(self) -> dict:
        """
        Collect billing metrics and evaluate alert thresholds.

        Returns:
            dict: Collected metrics and triggered alerts.
        """
        logger.info("Billing metrics task started")

        try:
            from api.services.billing.billingMetricsService import BillingMetricsService
            service = BillingMetricsService()
            metrics = service.collectMetrics()
            alerts = service.evaluateAlerts()
            # Posted here, not in evaluateAlerts: the admin metrics route calls that on every page view.
            for alert in alerts:
                if alert["severity"] == "HIGH":
                    postSlackAlert(
                        f"{_PREFIX}{alert['alertType']}",
                        _area(alert["alertType"]),
                        f"{alert['message']} (`{alert['alertType']}`). Details in billing_events and the Railway logs.",
                    )
            # Down to MEDIUM is better, not resolved.
            seen = {f"{_PREFIX}{alert['alertType']}" for alert in alerts}
            for name in openSlackAlerts():
                if name.startswith(_PREFIX) and name not in seen:
                    resolveSlackAlert(name)

            logger.info(
                f"Billing metrics task completed — "
                f"alerts_triggered={len(alerts)}"
            )
            return {
                "metrics": metrics,
                "alertsTriggered": len(alerts),
                "alerts": alerts,
            }
        except Exception as e:
            logger.error(f"Billing metrics task failed: {e}")
            postSlackAlert(
                f"{_PREFIX}metricsTaskFailed",
                JOBS,
                f"The billing metrics task failed ({type(e).__name__}), so payments, emails and the expiry sweep are "
                "not being checked. Details in the Railway logs.",
            )
            return {"error": str(e), "alertsTriggered": 0}
