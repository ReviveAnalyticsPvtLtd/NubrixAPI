"""
Posts one Slack message an hour while Gemini calls fail because the prepaid credits ran out.

Google has no low-balance alert or balance API for prepaid credits, so the first failed call is the
earliest signal. Every model from `utils.llm.getGenaiLlm` carries `creditsAlertHandler`.
`SLACK_ALERT_WEBHOOK_URL` is a Slack incoming webhook; without it nothing is posted.
"""

import os
import time

import httpx
import redis
from langchain_core.callbacks import BaseCallbackHandler

from utils.logger import logger

ALERT_KEY = "alerts:geminiCreditsDepleted"
ALERT_INTERVAL_SECONDS = 3600
_DEPLETED_TEXT = "prepayment credits are depleted"
_MESSAGE = (
    ":rotating_light: Gemini prepaid credits are depleted, so every AI feature in Nubrix is failing. "
    "Top up the balance in Google AI Studio. This alert repeats at most once an hour while calls keep failing."
)

_lastLocalAlert: float | None = None


def isCreditsDepleted(error: BaseException) -> bool:
    # The wrapper's message repeats the SDK error, but check the cause too in case that changes.
    for _ in range(3):
        if error is None:
            return False
        if _DEPLETED_TEXT in str(error).lower():
            return True
        error = error.__cause__
    return False


def _redisClient() -> redis.Redis:
    return redis.Redis(
        host=os.environ.get("REDIS_HOST", "localhost"),
        port=int(os.environ.get("REDIS_PORT", 6379)),
        password=os.environ.get("REDIS_PASSWORD") or None,
        socket_connect_timeout=2,
        socket_timeout=2,
    )


def _claimAlert() -> bool:
    """True for the first caller in the hour across all processes; per process when Redis is down."""
    global _lastLocalAlert
    try:
        client = _redisClient()
        try:
            return bool(client.set(ALERT_KEY, "1", nx=True, ex=ALERT_INTERVAL_SECONDS))
        finally:
            client.close()
    except redis.RedisError as exc:
        logger.warning(f"credits_alert: Redis unavailable, deduplicating in this process only ({type(exc).__name__})")
        now = time.monotonic()
        if _lastLocalAlert is not None and now - _lastLocalAlert < ALERT_INTERVAL_SECONDS:
            return False
        _lastLocalAlert = now
        return True


def alertIfCreditsDepleted(error: BaseException) -> None:
    if not isCreditsDepleted(error):
        return
    logger.error("credits_alert: Gemini prepaid credits are depleted")
    webhook = os.environ.get("SLACK_ALERT_WEBHOOK_URL")
    if not webhook or not _claimAlert():
        return
    try:
        response = httpx.post(webhook, json={"text": _MESSAGE}, timeout=5)
        if response.status_code != 200:
            logger.error(f"credits_alert: Slack answered {response.status_code}: {response.text[:200]}")
        else:
            logger.info("credits_alert: Slack alert sent")
    except httpx.HTTPError as exc:
        logger.error(f"credits_alert: Slack post failed ({type(exc).__name__})")


class _CreditsAlertHandler(BaseCallbackHandler):
    def on_llm_error(self, error: BaseException, **kwargs) -> None:
        alertIfCreditsDepleted(error)


creditsAlertHandler = _CreditsAlertHandler()
