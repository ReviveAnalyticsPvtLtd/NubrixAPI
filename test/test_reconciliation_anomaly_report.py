"""The 15-minute reconciliation saves its anomaly report and logs the real count."""
from unittest.mock import MagicMock, patch

SUMMARY = {'staleAttemptCount': 2, 'providerMismatchCount': 0, 'webhookAnomalyCount': 0, 'totalAnomalies': 2}


def _task(insertError=None):
    from nubrix.triggers.tasks.reconciliationTask import ReconciliationTask
    task = ReconciliationTask.__new__(ReconciliationTask)
    task.client = MagicMock()
    if insertError:
        task.client.table.return_value.insert.return_value.execute.side_effect = insertError
    return task


def _report(task):
    with patch('api.services.billing.reconciliationService.ReconciliationService') as service:
        service.return_value.generateReport.return_value = {'summary': dict(SUMMARY)}
        return task._generateAnomalyReport()


def test_anomaly_report_is_saved_without_a_user():
    task = _task()

    assert _report(task) == SUMMARY

    task.client.table.assert_called_once_with('billing_events')
    row = task.client.table.return_value.insert.call_args.args[0]
    assert row['user_id'] is None
    assert row['event_type'] == 'reconciliation.anomaly_report'
    assert row['metadata_json'] == SUMMARY


def test_a_failed_save_still_reports_the_real_count():
    task = _task(insertError=RuntimeError('insert refused'))

    with patch('nubrix.triggers.tasks.reconciliationTask.logger') as logger:
        summary = _report(task)

    assert summary == SUMMARY
    logger.warning.assert_called_once()
    assert 'insert refused' in logger.error.call_args.args[0]
