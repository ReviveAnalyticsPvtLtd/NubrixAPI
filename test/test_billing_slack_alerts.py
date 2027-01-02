"""Billing HIGH alerts and reconciliation anomalies reach Slack from the Celery tasks: one thread each, a reminder every 6 h, an all-clear."""

import pytest

import api.services.billing.billingMetricsService as billingMetricsModule
import api.services.billing.reconciliationService as reconciliationModule
from nubrix.triggers.tasks.billingMetricsTask import BillingMetricsTask
from nubrix.triggers.tasks.reconciliationTask import ReconciliationTask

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
    assert "expiry_sweep_stale" in posts[0]["text"]
    assert "26 hours" in posts[0]["text"]
    assert keys == {"alerts:quiet:billing:expiry_sweep_stale": SIX_HOURS}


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


@pytest.mark.parametrize("alertType,label", [
    ("failure_rate_spike", "Payments"),
    ("unresolved_attempts", "Payments"),
    ("notification_terminal_failure_rate", "Emails"),
    ("notification_backlog_stale", "Emails"),
    ("notification_dispatch_disabled", "Emails"),
    ("expiry_sweep_stale", "Background jobs"),
])
def test_only_payment_problems_are_called_payments(monkeypatch, slackAlerts, alertType, label):
    posts, _, _ = slackAlerts
    _metricsService(monkeypatch, [{**HIGH, "alertType": alertType}])

    BillingMetricsTask().execute()

    assert f"*{label}*" in posts[0]["text"] and "Billing alert" not in posts[0]["text"]


def test_an_alert_that_is_no_longer_raised_is_resolved_and_others_stay_open(monkeypatch, slackAlerts):
    posts, _, state = slackAlerts
    other = {**HIGH, "alertType": "unresolved_attempts", "message": "7 unresolved"}
    _metricsService(monkeypatch, [HIGH, other])
    BillingMetricsTask().execute()
    state["open"]["reconciliation:anomalies"] = b'{"ts": "ts-0", "text": "x"}'

    _metricsService(monkeypatch, [other])
    BillingMetricsTask().execute()

    assert len(posts) == 3 and "Resolved" in posts[2]["text"] and posts[2]["thread"] == "ts-1"
    assert set(state["open"]) == {"billing:unresolved_attempts", "reconciliation:anomalies"}


def test_an_alert_that_drops_to_medium_is_not_called_resolved(monkeypatch, slackAlerts):
    posts, _, state = slackAlerts
    backlog = {**HIGH, "alertType": "notification_backlog_stale"}
    _metricsService(monkeypatch, [backlog])
    BillingMetricsTask().execute()

    _metricsService(monkeypatch, [{**backlog, "severity": "MEDIUM"}])
    BillingMetricsTask().execute()

    assert len(posts) == 1 and list(state["open"]) == ["billing:notification_backlog_stale"]


def test_a_failed_check_resolves_nothing_and_the_next_good_one_resolves_the_failure(monkeypatch, slackAlerts):
    posts, _, state = slackAlerts
    _metricsService(monkeypatch, [HIGH])
    BillingMetricsTask().execute()
    _metricsService(monkeypatch, error=RuntimeError("supabase down"))
    BillingMetricsTask().execute()
    assert set(state["open"]) == {"billing:expiry_sweep_stale", "billing:metricsTaskFailed"}

    _metricsService(monkeypatch, [HIGH])
    BillingMetricsTask().execute()

    assert set(state["open"]) == {"billing:expiry_sweep_stale"}
    assert "Resolved" in posts[-1]["text"] and posts[-1]["thread"] == "ts-2"


def test_failed_metrics_task_posts_once(monkeypatch, slackAlerts):
    posts, keys, _ = slackAlerts
    _metricsService(monkeypatch, error=RuntimeError("supabase down"))

    for _ in range(2):
        result = BillingMetricsTask().execute()

    assert result["alertsTriggered"] == 0 and "error" in result
    assert len(posts) == 1
    assert "billing metrics task failed (RuntimeError)" in posts[0]["text"]
    assert "supabase down" not in posts[0]["text"]
    assert keys == {"alerts:quiet:billing:metricsTaskFailed": SIX_HOURS}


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
    assert "3 payment anomalies" in posts[0]["text"]
    assert keys == {"alerts:quiet:reconciliation:anomalies": SIX_HOURS}


def test_no_anomalies_post_nothing(monkeypatch, slackAlerts):
    posts, _, _ = slackAlerts
    task, rows = _reconciliationTask(monkeypatch, summary={"totalAnomalies": 0})

    task._generateAnomalyReport()

    assert posts == [] and rows == []


def test_anomalies_that_are_gone_are_resolved(monkeypatch, slackAlerts):
    posts, _, state = slackAlerts
    _reconciliationTask(monkeypatch, error=ValueError("bad row"))[0]._generateAnomalyReport()
    _reconciliationTask(monkeypatch, summary={"totalAnomalies": 3})[0]._generateAnomalyReport()
    assert set(state["open"]) == {"reconciliation:anomalies"}  # a report that runs closes the failure

    _reconciliationTask(monkeypatch, summary={"totalAnomalies": 0})[0]._generateAnomalyReport()

    assert state["open"] == {} and "Resolved" in posts[-1]["text"]


def test_failed_anomaly_report_posts(monkeypatch, slackAlerts):
    posts, _, _ = slackAlerts
    task, _ = _reconciliationTask(monkeypatch, error=ValueError("bad row"))

    result = task._generateAnomalyReport()

    assert result["totalAnomalies"] == 0
    assert len(posts) == 1
    assert "anomaly report failed (ValueError)" in posts[0]["text"]


def test_no_bot_token_posts_nothing_from_tasks(monkeypatch, slackAlerts):
    posts, _, _ = slackAlerts
    monkeypatch.delenv("SLACK_ALERT_BOT_TOKEN")
    _metricsService(monkeypatch, [HIGH])
    task, _ = _reconciliationTask(monkeypatch, summary={"totalAnomalies": 3})

    BillingMetricsTask().execute()
    task._generateAnomalyReport()

    assert posts == []
