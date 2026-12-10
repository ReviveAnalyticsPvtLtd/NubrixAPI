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
from utils.slackAlert import postSlackAlert

# A HIGH alert that stays true reposts every 6 hours as a reminder.
SLACK_REPEAT_SECONDS = 6 * 3600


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
                        f"billing:{alert['alertType']}",
                        f":rotating_light: Billing alert `{alert['alertType']}`: {alert['message']}. "
                        "Details in billing_events and the Railway logs.",
                        SLACK_REPEAT_SECONDS,
                    )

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
                "billing:metricsTaskFailed",
                f":warning: The billing metrics task failed ({type(e).__name__}), so billing alerts are not "
                "being checked. Details in the Railway logs.",
                SLACK_REPEAT_SECONDS,
            )
            return {"error": str(e), "alertsTriggered": 0}
