"""Reports a job that Celery stopped at its worker's `--time-limit` (supervisord.conf) to Slack.

Celery kills the hung process and starts a new one, but only logs it. Without the alert, a job that hangs on
every run would go unnoticed.
"""

__all__ = ["AlertingRequest"]

from celery.worker.request import Request

from utils.slackAlert import postSlackAlert

_REPEAT_SECONDS = 6 * 3600


class AlertingRequest(Request):
    def on_timeout(self, soft, timeout):
        super().on_timeout(soft, timeout)
        if soft:
            return
        # Posted from the worker's main process, and not in a thread: the replacement process is forked from here,
        # and it would keep any lock such a thread holds.
        postSlackAlert(
            f"job_stopped:{self.name}",
            f":warning: The background job `{self.name}` hung and was stopped after {timeout / 60:.0f} minutes. "
            "Its worker process was replaced. Details in the Railway logs.",
            _REPEAT_SECONDS,
        )
