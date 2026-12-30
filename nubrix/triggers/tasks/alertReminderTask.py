"""Follows up open Slack alerts that nothing else checks again: Gemini credits and stopped background jobs.

Billing and reconciliation alerts are left out: their own tasks look again every 15 to 30 minutes.
"""

__all__ = ["remind"]

from nubrix.triggers.stoppedJobAlert import ALERT_PREFIX
from utils.creditsAlert import ALERT_NAME
from utils.logger import logger
from utils.slackAlert import JOBS, openSlackAlerts, postSlackAlert, resolveSlackAlert


def remind() -> None:
    alerts = openSlackAlerts()
    if ALERT_NAME in alerts:
        _checkCredits()
    for name, alert in alerts.items():
        if name.startswith(ALERT_PREFIX):
            postSlackAlert(name, JOBS, alert["text"])


def _checkCredits() -> None:
    """One tiny model call: Google has no balance API. Still depleted, the model's own alert handler posts the reminder."""
    from nubrix.utils import getConfig
    from utils.llm import getGenaiLlm

    try:
        getGenaiLlm(getConfig("config.ini").get("METADATAGENERATOR", "model")).invoke(
            "Reply with OK.", max_retries=1)  # the default six tries take half a minute
    except Exception as exc:
        logger.info(f"credits_alert: the test call failed ({type(exc).__name__})")
    else:
        resolveSlackAlert(ALERT_NAME)
