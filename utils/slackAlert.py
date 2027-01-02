"""
Posts operational alerts to Slack: one thread per problem, with timed reminders and an all-clear.

`postSlackAlert` opens a thread the first time and replies in it once per interval while the problem lasts;
`resolveSlackAlert` closes it. A problem that is back within 6 hours continues its thread. Each area has its own label, owner to tag and reminder interval.

Needs `SLACK_ALERT_BOT_TOKEN` (scope chat:write) and `SLACK_ALERT_CHANNEL` (channel ID, with the app in it); without
them nothing is posted. An incoming webhook can't do this: it does not return the message ID that a reply needs.
`SLACK_ALERT_TAG` and `SLACK_ALERT_TAG_CREDITS` hold the Slack member IDs to tag.

Redis is shared by the API and Celery processes: `alerts:quiet:<name>` exists while an alert is quiet, the hash
`alerts:open` keeps each open problem's thread, and `alerts:closed:<name>` a closed one's. Nothing here raises: the caller's own work and errors carry on unchanged.
"""

import json
import os
import time
from typing import NamedTuple

import httpx
import redis
from redis.backoff import NoBackoff
from redis.retry import Retry

from utils.logger import logger


class AlertArea(NamedTuple):
    label: str
    tagVariable: str
    reminderSeconds: int


AI_CREDITS = AlertArea("AI credits", "SLACK_ALERT_TAG_CREDITS", 3600)
PAYMENTS = AlertArea("Payments", "SLACK_ALERT_TAG", 6 * 3600)
EMAILS = AlertArea("Emails", "SLACK_ALERT_TAG", 6 * 3600)
JOBS = AlertArea("Background jobs", "SLACK_ALERT_TAG", 6 * 3600)

# After a failed post the alert may retry after this long, not at once: a revoked token or a rate limit
# would otherwise get one post per failing event.
RETRY_AFTER_FAILURE_SECONDS = 300

_SLACK_URL = "https://slack.com/api/chat.postMessage"
_OPEN_KEY = "alerts:open"
_REUSE_THREAD_SECONDS = 6 * 3600

# Per-process fallback while Redis is down: alert name -> monotonic time before which it stays quiet.
_localQuietUntil: dict[str, float] = {}


class SlackError(Exception):
    """Slack answered with an error; the message is Slack's error code."""


def _setting(name: str) -> str:
    return os.environ.get(name, "").strip()


def _configured() -> bool:
    return bool(_setting("SLACK_ALERT_BOT_TOKEN") and _setting("SLACK_ALERT_CHANNEL"))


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


def _withRedis(action, default=None):
    """`action(client)`, or `default` when Redis fails."""
    try:
        client = _redisClient()
        try:
            return action(client)
        finally:
            client.close()
    except Exception as exc:
        logger.warning(f"slack_alert: Redis unavailable ({type(exc).__name__})")
        return default


def _claimAlert(name: str, intervalSeconds: int) -> bool:
    """True for the first caller in the interval across all processes; per process when Redis is down."""
    claimed = _withRedis(lambda client: bool(client.set(f"alerts:quiet:{name}", "1", nx=True, ex=intervalSeconds)))
    if claimed is not None:
        return claimed
    now = time.monotonic()
    if now < _localQuietUntil.get(name, 0):
        return False
    _localQuietUntil[name] = now + intervalSeconds
    return True


def _retrySoon(name: str) -> None:
    """After a failed post, shorten the quiet time so a later event tries again."""
    _localQuietUntil[name] = time.monotonic() + RETRY_AFTER_FAILURE_SECONDS
    _withRedis(lambda client: client.set(f"alerts:quiet:{name}", "1", ex=RETRY_AFTER_FAILURE_SECONDS))


def _post(text: str, thread: str | None = None) -> str:
    """Post to the alert channel, in `thread` when given. Returns the message ID; raises when Slack did not take it."""
    body = {"channel": _setting("SLACK_ALERT_CHANNEL"), "text": text}
    if thread:
        body["thread_ts"] = thread
    answer = httpx.post(
        _SLACK_URL, json=body, headers={"Authorization": f"Bearer {_setting('SLACK_ALERT_BOT_TOKEN')}"},
        timeout=5, trust_env=False,
    ).json()
    if not answer.get("ok"):
        raise SlackError(answer.get("error"))
    return answer["ts"]


def _tryPost(name: str, text: str, thread: str | None = None) -> str | None:
    try:
        messageId = _post(text, thread)
    except Exception as exc:
        # Only Slack's own error code is safe to log in full.
        reason = f"Slack answered {exc}" if isinstance(exc, SlackError) else type(exc).__name__
        logger.error(f"slack_alert: {name} post failed ({reason})")
        return None
    logger.info(f"slack_alert: {name} sent")
    return messageId


def openSlackAlerts() -> dict[str, dict]:
    """Every problem with an open thread: name -> {"ts": thread ID, "text": first message}."""
    found = _withRedis(lambda client: client.hgetall(_OPEN_KEY), {})
    return {name.decode(): json.loads(value) for name, value in found.items()}


def postSlackAlert(name: str, area: AlertArea, text: str, keepOpen: bool = True) -> bool:
    """
    Report the problem `name`, or remind about it in its thread, at most once per `area.reminderSeconds`.

    Call it as often as the problem is seen. `keepOpen=False` is for an event that nothing will ever resolve:
    each post is then a message of its own. True when Slack accepted a post.
    """
    if not _configured() or not _claimAlert(name, area.reminderSeconds):
        return False
    openAlert = openSlackAlerts().get(name) if keepOpen else None
    closedThread = _withRedis(lambda client: client.get(f"alerts:closed:{name}")) if keepOpen and not openAlert else None
    if openAlert:
        intro, thread = ":repeat: Still not fixed.", openAlert["ts"]
    elif closedThread:
        intro, thread = ":rotating_light: It is back.", closedThread.decode()
    else:
        intro, thread = f":rotating_light: *{area.label}*:", None
    owner = _setting(area.tagVariable)
    messageId = _tryPost(name, f"{intro} {text}" + (f" <@{owner}>" if owner else ""), thread)
    if messageId is None:
        _retrySoon(name)
        return False
    if keepOpen and not openAlert:
        _withRedis(lambda client: client.hset(_OPEN_KEY, name, json.dumps({"ts": thread or messageId, "text": text})))
    return True


def resolveSlackAlert(name: str) -> None:
    """Say in the thread of `name` that the problem is gone, and close it. Does nothing when it is not open."""
    if not _configured():
        return
    value = _withRedis(lambda client: client.hget(_OPEN_KEY, name))
    # The claim lets one process post when several see the recovery, and spaces the tries when Slack refuses.
    if not value or not _claimAlert(f"resolved:{name}", RETRY_AFTER_FAILURE_SECONDS):
        return
    thread = json.loads(value)["ts"]
    if _tryPost(name, ":white_check_mark: Resolved. This problem is no longer seen.", thread):
        _withRedis(lambda client: (
            client.set(f"alerts:closed:{name}", thread, ex=_REUSE_THREAD_SECONDS),
            client.hdel(_OPEN_KEY, name),
            client.delete(f"alerts:quiet:{name}"),
        ))
