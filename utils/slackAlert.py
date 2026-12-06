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

_lastLocalAlert: dict[str, float] = {}


def _redisClient() -> redis.Redis:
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
        last = _lastLocalAlert.get(name)
        if last is not None and now - last < intervalSeconds:
            return False
        _lastLocalAlert[name] = now
        return True


def _releaseAlert(name: str) -> None:
    """Let the next attempt post again after a failed post."""
    _lastLocalAlert.pop(name, None)
    try:
        client = _redisClient()
        try:
            client.delete(f"alerts:{name}")
        finally:
            client.close()
    except Exception:
        pass


def _post(webhook: str, text: str) -> int:
    # The transport, not httpx.post: httpx's client logs each request URL at INFO, Celery logs INFO, and the URL is the secret.
    request = httpx.Request("POST", webhook, json={"text": text}, extensions={"timeout": httpx.Timeout(5).as_dict()})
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
    _releaseAlert(name)
    return False
