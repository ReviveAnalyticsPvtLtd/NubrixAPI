"""
celery.py

Celery application + beat schedule for NubrixAI billing/subscription/credit/cron jobs.
All times are UTC. See the schedule dict below for exact cadences.
"""

__all__ = ["celeryApp"]


from nubrix.triggers.tasks.pastDueSuspensionTask import PastDueSuspensionTask
from nubrix.triggers.tasks.generateForecasts import GenerateForecasts
from nubrix.triggers.tasks.renewalLifecycleTask import RenewalLifecycleTask
from nubrix.triggers.tasks.annualRenewalTask import AnnualRenewalTask
from nubrix.triggers.tasks.reconciliationTask import ReconciliationTask
from nubrix.triggers.tasks.paymentOperationTask import PaymentOperationTask
from nubrix.triggers.tasks.billingMetricsTask import BillingMetricsTask
from nubrix.triggers.tasks.entitlementBoundaryTask import EntitlementBoundaryTask
from nubrix.triggers.tasks.subscriptionExpiryTask import SubscriptionExpiryTask
from nubrix.triggers.tasks.creditReconciliationTask import CreditReconciliationTask
from nubrix.triggers.tasks.adminSessionCleanupTask import AdminSessionCleanupTask
from nubrix.triggers.tasks.monthlyRenewalTask import MonthlyRenewalTask
from nubrix.triggers.tasks.userErasureTask import UserErasureTask
from nubrix.triggers.tasks.adminTrialCreditSyncTask import AdminTrialCreditSyncTask
from nubrix.triggers.tasks.notificationDispatchTask import (
    NotificationDispatchTask,
    recordNotificationHeartbeat,
)
from nubrix.triggers.tasks.notificationReconciliationTask import NotificationReconciliationTask
from nubrix.triggers.tasks.notificationCleanupTask import NotificationCleanupTask
from nubrix.triggers.tasks.databaseImportTask import (
    IMPORT_BATCH_TASK,
    IMPORT_TASK_OPTIONS,
    importBatch,
)
from nubrix.triggers.tasks import alertReminderTask, scanBatchTask
from nubrix.triggers.redisTimeouts import REDIS_TIMEOUT_SETTINGS
from celery.schedules import crontab
from celery.signals import setup_logging, task_success
from celery import Celery
from nubrix.triggers.stoppedJobAlert import ALERT_PREFIX
from utils.logStreams import routeRootLogger
from utils.slackAlert import resolveSlackAlert
import os

APP_NAME = "NubrixAI"
_redisUrl = f'redis://default:{os.environ.get("REDIS_PASSWORD")}@{os.environ.get("REDIS_HOST")}:{os.environ.get("REDIS_PORT")}'

celeryApp = Celery(APP_NAME, broker=_redisUrl, backend=_redisUrl)
celeryApp.conf.update(REDIS_TIMEOUT_SETTINGS)
celeryApp.Task.Request = "nubrix.triggers.stoppedJobAlert:AlertingRequest"


@setup_logging.connect
def _logBelowErrorToStdout(loglevel, format, **_):
    """Celery logs to stderr by default, which Railway tags as an error even for INFO."""
    routeRootLogger(loglevel, format)


@task_success.connect
def _resolveStoppedJobAlert(sender, **_):
    resolveSlackAlert(f"{ALERT_PREFIX}{sender.name}")


@celeryApp.task(name=f"{APP_NAME}.generateForecasts")
def sendForecasts():
    return GenerateForecasts().generateAndSendForecasts()

@celeryApp.task(name=f"{APP_NAME}.monthlyRenewal")
def runMonthlyRenewal():
    return MonthlyRenewalTask().execute()

@celeryApp.task(name=f"{APP_NAME}.annualRenewal")
def runAnnualRenewal():
    return AnnualRenewalTask().execute()

@celeryApp.task(name=f"{APP_NAME}.renewalLifecycle")
def runRenewalLifecycle():
    return RenewalLifecycleTask().execute()

@celeryApp.task(name=f"{APP_NAME}.pastDueSuspension")
def runPastDueSuspension():
    return PastDueSuspensionTask().execute()

@celeryApp.task(name=f"{APP_NAME}.entitlementBoundary")
def runEntitlementBoundary():
    return EntitlementBoundaryTask().execute()

@celeryApp.task(name=f"{APP_NAME}.reconciliation")
def runReconciliation():
    return ReconciliationTask().execute()

@celeryApp.task(name=f"{APP_NAME}.billingMetrics")
def runBillingMetrics():
    return BillingMetricsTask().execute()

@celeryApp.task(name=f"{APP_NAME}.paymentOperations")
def runPaymentOperations():
    return PaymentOperationTask().execute()

@celeryApp.task(name=f"{APP_NAME}.subscriptionExpiry")
def runSubscriptionExpiry():
    return SubscriptionExpiryTask().execute()

@celeryApp.task(name=f"{APP_NAME}.creditReconciliation")
def runCreditReconciliation():
    return CreditReconciliationTask().execute()

@celeryApp.task(name=f"{APP_NAME}.adminSessionCleanup")
def runAdminSessionCleanup():
    return AdminSessionCleanupTask().execute()

@celeryApp.task(name=f"{APP_NAME}.userErasure")
def runUserErasure(requestId: str):
    return UserErasureTask().execute(requestId)

@celeryApp.task(name=f"{APP_NAME}.userErasureSweep")
def runUserErasureSweep():
    return UserErasureTask().sweep()

@celeryApp.task(name=f"{APP_NAME}.adminTrialCreditSync")
def syncAdminTrialCredits(extensionId: str):
    return AdminTrialCreditSyncTask().execute(extensionId)

@celeryApp.task(name=f"{APP_NAME}.adminTrialCreditSyncSweep")
def sweepAdminTrialCreditSync():
    return AdminTrialCreditSyncTask().sweep()

@celeryApp.task(name=f"{APP_NAME}.notificationDispatch")
def runNotificationDispatch():
    recordNotificationHeartbeat()
    return NotificationDispatchTask().execute()

@celeryApp.task(name=f"{APP_NAME}.notificationReconciliation")
def runNotificationReconciliation():
    return NotificationReconciliationTask().execute()

@celeryApp.task(name=f"{APP_NAME}.notificationCleanup")
def runNotificationCleanup():
    return NotificationCleanupTask().execute()

@celeryApp.task(name=IMPORT_BATCH_TASK, **IMPORT_TASK_OPTIONS)
def runImportBatch(self, projectId: str, userId: str, jobId: str, sealed: str, tables: list, start: int):
    importBatch(self, projectId, userId, jobId, sealed, tables, start)

@celeryApp.task(name=scanBatchTask.PROCESS_TASK, **scanBatchTask.SCAN_TASK_OPTIONS)
def runProcessScanBatch(self, batchId: str):
    scanBatchTask.processBatch(self, batchId)

@celeryApp.task(name=scanBatchTask.KPI_TASK, ignore_result=True)
def runScanBatchKpis(projectId: str, userId: str):
    scanBatchTask.generateKpis(projectId, userId)

# no acks_late: a page that crashes the worker must not come back for ever
@celeryApp.task(name=scanBatchTask.REVIEW_TASK, ignore_result=True)
def runReviewScanBatch(batchId: str):
    scanBatchTask.reviewBatch(batchId)

@celeryApp.task(name=scanBatchTask.WATCHDOG_TASK)
def runScanBatchWatchdog():
    return scanBatchTask.watch(celeryApp)

@celeryApp.task(name=scanBatchTask.MAINTENANCE_TASK)
def runScanBatchMaintenance():
    return scanBatchTask.maintain()

# The limit keeps a test call that never answers from holding a worker of the main queue.
@celeryApp.task(name=f"{APP_NAME}.alertReminders", soft_time_limit=60)
def runAlertReminders():
    alertReminderTask.remind()

# Imports and scans have their own worker programs (supervisord `celery-imports`, `celery-scans`), so they never
# hold the default queue's workers, and a scan never waits behind an hours-long import. The reviews of finished scans
# have a third (`celery-reviews`), so they never hold a place that a scan needs.
celeryApp.conf.task_routes = {
    IMPORT_BATCH_TASK: {"queue": "imports"},
    scanBatchTask.PROCESS_TASK: {"queue": scanBatchTask.SCAN_QUEUE},
    scanBatchTask.KPI_TASK: {"queue": scanBatchTask.SCAN_QUEUE},
    scanBatchTask.REVIEW_TASK: {"queue": scanBatchTask.REVIEW_QUEUE},
}


celeryApp.conf.beat_schedule = {
    "payment-operations-every-minute": {"task": f"{APP_NAME}.paymentOperations", "schedule": crontab(minute="*")},
    "monthly-renewal-hourly": {"task": f"{APP_NAME}.monthlyRenewal", "schedule": crontab(minute=0)},
    "annual-renewal-daily": {"task": f"{APP_NAME}.annualRenewal", "schedule": crontab(minute=30, hour=0)},
    "renewal-reminders-daily": {"task": f"{APP_NAME}.renewalLifecycle", "schedule": crontab(minute=0, hour=2)},
    "past-due-suspension-every-30min": {"task": f"{APP_NAME}.pastDueSuspension", "schedule": crontab(minute="*/30")},
    "entitlement-boundary-every-30min": {"task": f"{APP_NAME}.entitlementBoundary", "schedule": crontab(minute="*/30")},
    "reconciliation-every-15min": {"task": f"{APP_NAME}.reconciliation", "schedule": crontab(minute="*/15")},
    "billing-metrics-every-30min": {"task": f"{APP_NAME}.billingMetrics", "schedule": crontab(minute="*/30")},
    "subscription-expiry-daily": {"task": f"{APP_NAME}.subscriptionExpiry", "schedule": crontab(minute=0, hour=1)},
    "credit-reconciliation-hourly": {"task": f"{APP_NAME}.creditReconciliation", "schedule": crontab(minute=0)},
    "admin-session-cleanup-daily": {"task": f"{APP_NAME}.adminSessionCleanup", "schedule": crontab(minute=0, hour=3)},
    "user-erasure-recovery-every-minute": {"task": f"{APP_NAME}.userErasureSweep", "schedule": crontab(minute="*")},
    "admin-trial-credit-sync-every-minute": {"task": f"{APP_NAME}.adminTrialCreditSyncSweep", "schedule": crontab(minute="*")},
    "notification-dispatch-every-minute": {"task": f"{APP_NAME}.notificationDispatch", "schedule": crontab(minute="*")},
    "notification-reconciliation-every-5min": {"task": f"{APP_NAME}.notificationReconciliation", "schedule": crontab(minute="*/5")},
    "notification-cleanup-daily": {"task": f"{APP_NAME}.notificationCleanup", "schedule": crontab(minute=0, hour=4)},
    "alert-reminders-every-5min": {"task": f"{APP_NAME}.alertReminders", "schedule": crontab(minute="*/5")},
    "scan-batch-watchdog-every-2min": {"task": scanBatchTask.WATCHDOG_TASK, "schedule": crontab(minute="*/2")},
    "scan-batch-maintenance-daily": {"task": scanBatchTask.MAINTENANCE_TASK, "schedule": crontab(minute=30, hour=4)},
}
celeryApp.conf.timezone = "UTC"
# Overlapping deploys run two beats; this one sends each scheduled run once (ISS-066).
celeryApp.conf.beat_scheduler = "nubrix.triggers.beatGuard:SingleSendScheduler"
