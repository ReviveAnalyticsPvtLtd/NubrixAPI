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

from utils.logger import logger

_lastLocalAlert: dict[str, float] = {}


def _redisClient() -> redis.Redis:
    return redis.Redis(
        host=os.environ.get("REDIS_HOST", "localhost"),
        port=int(os.environ.get("REDIS_PORT", 6379)),
        password=os.environ.get("REDIS_PASSWORD") or None,
        socket_connect_timeout=2,
        socket_timeout=2,
    )


def _claimAlert(name: str, intervalSeconds: int) -> bool:
    """True for the first caller in the interval across all processes; per process when Redis is down."""
    try:
        client = _redisClient()
        try:
            return bool(client.set(f"alerts:{name}", "1", nx=True, ex=intervalSeconds))
        finally:
            client.close()
    except redis.RedisError as exc:
        logger.warning(f"slack_alert: Redis unavailable, deduplicating {name} in this process only ({type(exc).__name__})")
        now = time.monotonic()
        last = _lastLocalAlert.get(name)
        if last is not None and now - last < intervalSeconds:
            return False
        _lastLocalAlert[name] = now
        return True


def postSlackAlert(name: str, text: str, intervalSeconds: int) -> bool:
    """Post `text` unless `name` was already posted within `intervalSeconds`. True when Slack accepted it."""
    webhook = os.environ.get("SLACK_ALERT_WEBHOOK_URL")
    if not webhook or not _claimAlert(name, intervalSeconds):
        return False
    try:
        response = httpx.post(webhook, json={"text": text}, timeout=5)
    except httpx.HTTPError as exc:
        logger.error(f"slack_alert: {name} post failed ({type(exc).__name__})")
        return False
    if response.status_code != 200:
        logger.error(f"slack_alert: {name} got {response.status_code} from Slack: {response.text[:200]}")
        return False
    logger.info(f"slack_alert: {name} sent")
    return True
