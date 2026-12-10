"""Billing HIGH alerts and reconciliation anomalies reach Slack from the Celery tasks, each at most once per 6 h."""

import pytest

import api.services.billing.billingMetricsService as billingMetricsModule
import api.services.billing.reconciliationService as reconciliationModule
from nubrix.triggers.tasks.billingMetricsTask import BillingMetricsTask
from nubrix.triggers.tasks.reconciliationTask import ReconciliationTask
WEBHOOK = "https://hooks.slack.test/services/T0/B0/x"  # the slackAlerts fixture in conftest.py sets this

SIX_HOURS = 6 * 3600

HIGH = {"alertType": "expiry_sweep_stale", "severity": "HIGH", "threshold": 26, "actualValue": 29.5,
        "message": "No successful subscription expiry sweep within 26 hours"}
MEDIUM = {"alertType": "webhook_backlog", "severity": "MEDIUM", "threshold": 10, "actualValue": 12,
          "message": "Webhook processing backlog (12) exceeds threshold (10)"}


def _metricsService(monkeypatch, alertList=None, error=None):
    class FakeService:
        def collectMetrics(self):
            if error:
                raise error
            return {}

        def evaluateAlerts(self):
            return alertList

    monkeypatch.setattr(billingMetricsModule, "BillingMetricsService", FakeService)


def test_high_billing_alert_posts_and_medium_does_not(monkeypatch, slackAlerts):
    posts, keys, _ = slackAlerts
    _metricsService(monkeypatch, [HIGH, MEDIUM])

    result = BillingMetricsTask().execute()

    assert result["alertsTriggered"] == 2
    assert len(posts) == 1
    assert posts[0][0] == WEBHOOK
    assert "expiry_sweep_stale" in posts[0][1]["text"]
    assert "26 hours" in posts[0][1]["text"]
    assert keys == {"alerts:billing:expiry_sweep_stale": SIX_HOURS}


def test_same_billing_alert_posts_once_in_six_hours(monkeypatch, slackAlerts):
    posts, _, _ = slackAlerts
    _metricsService(monkeypatch, [HIGH])

    for _ in range(3):
        BillingMetricsTask().execute()

    assert len(posts) == 1


def test_each_high_alert_type_posts_its_own_message(monkeypatch, slackAlerts):
    posts, _, _ = slackAlerts
    other = {**HIGH, "alertType": "unresolved_attempts", "message": "Unresolved payment attempts (7) exceeds threshold (5)"}
    _metricsService(monkeypatch, [HIGH, other])

    BillingMetricsTask().execute()

    assert len(posts) == 2


def test_failed_metrics_task_posts_once(monkeypatch, slackAlerts):
    posts, keys, _ = slackAlerts
    _metricsService(monkeypatch, error=RuntimeError("supabase down"))

    for _ in range(2):
        result = BillingMetricsTask().execute()

    assert result["alertsTriggered"] == 0 and "error" in result
    assert len(posts) == 1
    assert "billing metrics task failed (RuntimeError)" in posts[0][1]["text"]
    assert "supabase down" not in posts[0][1]["text"]
    assert keys == {"alerts:billing:metricsTaskFailed": SIX_HOURS}


class _FakeTable:
    def __init__(self, rows):
        self.rows = rows

    def insert(self, row):
        self.rows.append(row)
        return self

    def execute(self):
        return None


def _reconciliationTask(monkeypatch, summary=None, error=None):
    class FakeService:
        def generateReport(self):
            if error:
                raise error
            return {"summary": summary}

    monkeypatch.setattr(reconciliationModule, "ReconciliationService", FakeService)
    task = ReconciliationTask.__new__(ReconciliationTask)
    rows = []
    task.client = type("Client", (), {"table": lambda self, name: _FakeTable(rows)})()
    return task, rows


def test_reconciliation_anomalies_post_once(monkeypatch, slackAlerts):
    posts, keys, _ = slackAlerts
    task, rows = _reconciliationTask(monkeypatch, summary={"totalAnomalies": 3})

    for _ in range(2):
        assert task._generateAnomalyReport() == {"totalAnomalies": 3}

    assert len(rows) == 2
    assert len(posts) == 1
    assert "3 payment anomalies" in posts[0][1]["text"]
    assert keys == {"alerts:reconciliation:anomalies": SIX_HOURS}


def test_no_anomalies_post_nothing(monkeypatch, slackAlerts):
    posts, _, _ = slackAlerts
    task, rows = _reconciliationTask(monkeypatch, summary={"totalAnomalies": 0})

    task._generateAnomalyReport()

    assert posts == [] and rows == []


def test_failed_anomaly_report_posts(monkeypatch, slackAlerts):
    posts, _, _ = slackAlerts
    task, _ = _reconciliationTask(monkeypatch, error=ValueError("bad row"))

    result = task._generateAnomalyReport()

    assert result["totalAnomalies"] == 0
    assert len(posts) == 1
    assert "anomaly report failed (ValueError)" in posts[0][1]["text"]


def test_no_webhook_posts_nothing_from_tasks(monkeypatch, slackAlerts):
    posts, _, _ = slackAlerts
    monkeypatch.delenv("SLACK_ALERT_WEBHOOK_URL")
    _metricsService(monkeypatch, [HIGH])
    task, _ = _reconciliationTask(monkeypatch, summary={"totalAnomalies": 3})

    BillingMetricsTask().execute()
    task._generateAnomalyReport()

    assert posts == []
