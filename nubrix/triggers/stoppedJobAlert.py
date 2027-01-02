"""Reports a job that Celery stopped at its worker's `--time-limit` (supervisord.conf) to Slack.

Celery kills the hung process and starts a new one, but only logs it. Without the alert, a job that hangs on
every run would go unnoticed. A scheduled job's alert stays open until the job succeeds again (celery.py).
"""

__all__ = ["ALERT_PREFIX", "AlertingRequest"]

from celery.worker.request import Request

from utils.slackAlert import JOBS, postSlackAlert

ALERT_PREFIX = "job_stopped:"


class AlertingRequest(Request):
    def on_timeout(self, soft, timeout):
        super().on_timeout(soft, timeout)
        if soft:
            return
        # Posted from the worker's main process, and not in a thread: the replacement process is forked from here,
        # and it would keep any lock such a thread holds.
        postSlackAlert(
            f"{ALERT_PREFIX}{self.name}",
            JOBS,
            f"The background job `{self.name}` hung and was stopped after {timeout / 60:.0f} minutes. "
            "Its worker process was replaced. Details in the Railway logs.",
            # A job that only runs on request may never run again, so there is nothing to wait for.
            keepOpen=any(entry["task"] == self.name for entry in self.app.conf.beat_schedule.values()),
        )
