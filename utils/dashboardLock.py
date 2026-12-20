"""
dashboardLock.py

One writer at a time for a project's dashboardConfig.json, one for its KPI list insights.json, one for its page
insights dashboardInsights.json and one for its blends blendConfig.json, across every API process and replica. Also one
table write or delete at a time per transformation.

Each write reads the whole file, changes it and uploads it whole, so two overlapping writes lose one.
A writer holds the file's lock from its read to its upload. Work that takes long (widget re-runs, chart generation,
KPI generation) stays outside it. A path that holds both takes dashboardConfigLock first, then insightsLock.
"""

__all__ = ["DashboardBusyError", "dashboardConfigLock", "insightsLock", "dashboardInsightsLock", "blendConfigLock", "transformationLock"]

import asyncio
import os

import redis
from redis.exceptions import LockError, RedisError

from utils.exceptionHandler import CustomException
from utils.logger import logger

# A hold is a few storage calls; the reporting batch also names a new automatic page (one short LLM call).
HOLD_SECONDS = 60
WAIT_SECONDS = 20
BUSY_MESSAGE = "This dashboard is being saved. Please try again in a moment."

_client = None


class DashboardBusyError(CustomException):
    """The lock stayed held for the whole wait, or Redis could not be reached. Nothing was written."""

    def __init__(self, error: Exception, uiMessage: str = BUSY_MESSAGE) -> None:
        super().__init__(error, statusCode=503, uiMessage=uiMessage)


def _redis() -> redis.Redis:
    """Build the client on first use, so importing needs no Redis settings."""
    global _client
    if _client is None:
        _client = redis.Redis(
            host=os.environ["REDIS_HOST"],
            port=int(os.environ["REDIS_PORT"]),
            password=os.environ["REDIS_PASSWORD"],
            socket_connect_timeout=5,
            socket_timeout=10,
        )
    return _client


class dashboardConfigLock:
    """Hold the project's dashboard lock for a `with` or `async with` block; raise DashboardBusyError when it can't."""

    _key = "dashboardConfig"
    _busyMessage = BUSY_MESSAGE
    _holdSeconds = HOLD_SECONDS

    def __init__(self, projectId: str) -> None:
        self._projectId = projectId
        # Not thread-local: `async with` takes and gives back the lock on worker threads that may differ.
        self._lock = _redis().lock(f"{self._key}:{projectId}", timeout=self._holdSeconds,
                                   blocking_timeout=WAIT_SECONDS, thread_local=False)

    def __enter__(self) -> None:
        try:
            acquired = self._lock.acquire()
        except RedisError as error:
            raise DashboardBusyError(error, self._busyMessage) from error
        if not acquired:
            raise DashboardBusyError(TimeoutError(f"{self._key}:{self._projectId} stayed locked for {WAIT_SECONDS} s"),
                                     self._busyMessage)

    def __exit__(self, *_) -> None:
        try:
            self._lock.release()
        except (LockError, RedisError) as error:
            # The write is done. A lock that ran out first means another writer may have overlapped this one.
            logger.warning(f"{self._key}:{self._projectId} lock was not released cleanly: {type(error).__name__}")

    async def __aenter__(self) -> None:
        await asyncio.to_thread(self.__enter__)

    async def __aexit__(self, *_) -> None:
        await asyncio.to_thread(self.__exit__)


class insightsLock(dashboardConfigLock):
    """The same lock for the project's KPI list insights.json. Taken after dashboardConfigLock when a path holds both."""

    _key = "insights"
    _busyMessage = "These KPIs are being saved. Please try again in a moment."


class dashboardInsightsLock(dashboardConfigLock):
    """The same lock for the project's page insights dashboardInsights.json."""

    _key = "dashboardInsights"
    _busyMessage = "These insights are being saved. Please try again in a moment."


class blendConfigLock(dashboardConfigLock):
    """The same lock for the project's blends blendConfig.json."""

    _key = "blendConfig"
    _busyMessage = "The blends are being saved. Please try again in a moment."


class transformationLock(dashboardConfigLock):
    """One table write (apply, rollback), metadata rebuild after one, or delete at a time for a transformation;
    takes its transformationId.

    Without it a delete landing between an apply's claim and its write leaves a table no row or key points to, and
    one landing during the rebuild has its key written back with no file behind it.
    """

    _key = "transformation"
    _busyMessage = "This transformation is being saved. Please try again in a moment."
    # The hold covers a whole table upload.
    _holdSeconds = 300
