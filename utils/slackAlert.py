"""
Posts operational alerts to a Slack incoming webhook, each alert at most once per interval.

`SLACK_ALERT_WEBHOOK_URL` holds the webhook; without it nothing is posted. One Redis key per alert
(`alerts:<name>`) is shared by the API and Celery processes. A post never raises: the caller's own
work and errors carry on unchanged.
"""

import os
import time

import httpx
import redis
from redis.backoff import NoBackoff
from redis.retry import Retry

from utils.logger import logger

# After a failed post the alert may retry after this long, not at once: a revoked or rate-limited webhook
# would otherwise get one post per failing event.
RETRY_AFTER_FAILURE_SECONDS = 300

# Per-process fallback while Redis is down: alert name -> monotonic time before which it stays quiet.
_localQuietUntil: dict[str, float] = {}


def _redisClient() -> redis.Redis:
    # Also used by ScanBatchStore.reviewOn: the scan calls `status` and `result` wait for it and need these short limits.
    # No retries: redis-py's default retries with backoff would hold a failing request for ~12 s.
    return redis.Redis(
        host=os.environ.get("REDIS_HOST", "localhost"),
        port=int(os.environ.get("REDIS_PORT", 6379)),
        password=os.environ.get("REDIS_PASSWORD") or None,
        socket_connect_timeout=2,
        socket_timeout=2,
        retry=Retry(NoBackoff(), 0),
    )


def _claimAlert(name: str, intervalSeconds: int) -> bool:
    """True for the first caller in the interval across all processes; per process when Redis is down."""
    try:
        client = _redisClient()
        try:
            return bool(client.set(f"alerts:{name}", "1", nx=True, ex=intervalSeconds))
        finally:
            client.close()
    except Exception as exc:
        logger.warning(f"slack_alert: Redis unavailable, deduplicating {name} in this process only ({type(exc).__name__})")
        now = time.monotonic()
        if now < _localQuietUntil.get(name, 0):
            return False
        _localQuietUntil[name] = now + intervalSeconds
        return True


def _retrySoon(name: str, intervalSeconds: int) -> None:
    """After a failed post, shorten the quiet time so a later event tries again."""
    seconds = min(RETRY_AFTER_FAILURE_SECONDS, intervalSeconds)
    _localQuietUntil[name] = time.monotonic() + seconds
    try:
        client = _redisClient()
        try:
            client.set(f"alerts:{name}", "1", ex=seconds)
        finally:
            client.close()
    except Exception:
        pass


def _post(webhook: str, text: str) -> int:
    # The transport, not httpx.post: httpx's client logs each request URL at INFO, Celery logs INFO, and the URL is the secret.
    request = httpx.Request(
        "POST", webhook, json={"text": text}, headers={"User-Agent": "nubrix-alerts"},
        extensions={"timeout": httpx.Timeout(5).as_dict()},
    )
    with httpx.HTTPTransport() as transport:
        response = transport.handle_request(request)
        response.read()
        return response.status_code


def postSlackAlert(name: str, text: str, intervalSeconds: int) -> bool:
    """Post `text` unless `name` was already posted within `intervalSeconds`. True when Slack accepted it."""
    webhook = os.environ.get("SLACK_ALERT_WEBHOOK_URL", "").strip()
    if not webhook or not _claimAlert(name, intervalSeconds):
        return False
    try:
        status = _post(webhook, text)
    except Exception as exc:
        status, reason = None, type(exc).__name__
    else:
        reason = f"Slack answered {status}"
    if status == 200:
        logger.info(f"slack_alert: {name} sent")
        return True
    logger.error(f"slack_alert: {name} post failed ({reason})")
    _retrySoon(name, intervalSeconds)
    return False
