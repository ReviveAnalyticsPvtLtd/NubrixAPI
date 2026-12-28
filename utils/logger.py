"""
logger.py

This module configures the Loguru logger for the application.
It sets up:
- Colored console logging for better readability during development.
- File logging with log rotation for persistent storage and debugging.

The logger writes:
- To stdout with color formatting for human-friendly logs.
- To 'logs/runLogs.log' with DEBUG level and 1 MB file rotation.

Usage:
    from logger import logger
    logger.info("Something happened")
"""

__version__ = "1.0.0"
__author__ = "Rauhan Ahmed Siddiqui"
__all__ = ["logger"]


from logtail import LogtailHandler
from loguru import logger
import concurrent.futures.thread  # noqa: F401  before `_keepForksSafe`, so a waiting fork doesn't hold up `asyncio.to_thread`
import threading
import requests
import queue
import time
import sys
import os

# Other users' details land here, and sandbox runs have their own uids.
os.makedirs("logs", mode=0o700, exist_ok=True)

logger.remove()


def _notQuiet(record) -> bool:
    """False for a line logged inside `logger.contextualize(quiet=True)`, which mutes the thread (or task) it is in.

    `logger.disable` switches a name off for the whole process, so it also drops what every other thread logs
    meanwhile. Every sink below takes this filter.
    """
    return not record["extra"].get("quiet")


def _keepForksSafe(handler: LogtailHandler) -> None:
    """Make a fork wait for an upload in progress, and give the new process its own empty queue and connection.

    Any lock the upload thread holds when the process is copied (an import, a name lookup) stays locked for good in
    the copy. Celery's workers are forked about when the first upload starts, and froze at their first request or
    database connection. Those locks are taken as an upload starts. One that is still running after 5 seconds is
    waiting for the log service, and the app must not wait for that.
    """
    uploadLock = threading.Lock()
    uploader = handler.uploader
    uploadStarted = 0
    fork = threading.local()

    def upload(frame):
        nonlocal uploadStarted
        uploadStarted = time.monotonic()
        with uploadLock:
            return uploader(frame)

    def waitForUpload():
        fork.hasLock = False  # stays so if a signal handler raises during the wait
        # never 0: another thread's fork may have the lock for a moment
        fork.hasLock = uploadLock.acquire(timeout=max(.1, uploadStarted + 5 - time.monotonic()))

    def releaseInParent():
        if fork.hasLock:
            uploadLock.release()

    def resetInChild():
        nonlocal uploadLock
        uploadLock = threading.Lock()
        handler.pipe = queue.Queue(maxsize=handler.buffer_capacity)
        uploader.session = requests.Session()

    handler.uploader = upload
    os.register_at_fork(before=waitForUpload, after_in_parent=releaseInParent, after_in_child=resetInChild)


_logtail_host = os.environ.get("LOGTAIL_HOST")
# without a token the shipper would still try to send, and retry, so nothing is shipped then
if os.environ.get("LOGTAIL_TOKEN"):
    logtailHandler = LogtailHandler(
        source_token = os.environ.get("LOGTAIL_TOKEN"),
        **( {"host": _logtail_host} if _logtail_host else {} )
    )
    if hasattr(os, "register_at_fork"):  # not on Windows, which can't fork
        _keepForksSafe(logtailHandler)
    logger.add(
        logtailHandler,
        level="INFO",
        filter=_notQuiet,
    )
logger.add(
    sys.stdout,
    colorize=True,
    format="<green>{time}</green> | <level>{level}</level> | <cyan>{message}</cyan>",
    level="INFO",
    filter=_notQuiet,
)
logger.add(
    "logs/runLogs.log",
    level="DEBUG",
    rotation="1 MB",
    diagnose=False,
    filter=_notQuiet,
)