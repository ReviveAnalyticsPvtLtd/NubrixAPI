"""Celery, gunicorn and uvicorn write lines below ERROR to stdout and errors to stderr.

Railway tags every stderr line as an error. Each check runs in a child process, because pytest captures streams
and the logging setup is process-wide.
"""
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

CELERY = """
import logging
from nubrix.triggers.celery import celeryApp

celeryApp.log.setup(loglevel="INFO")  # what `celery worker` and `celery beat` call at start
logging.getLogger("celery.beat").info("info-canary Scheduler: Sending due task")
logging.getLogger("celery.app.trace").warning("warning-canary")
logging.getLogger("celery.worker").error("error-canary")
"""

# Logtail's shipper holds start-up lines in its queue; its flush thread can't reach the closed port. os._exit skips
# the shutdown flush, which would wait out the shipper's retries.
CELERY_WITH_LOGTAIL = CELERY + """
import os, sys
sys.stdout.flush(); sys.stderr.flush()
os._exit(0)
"""

GUNICORN = """
import logging, runpy
from gunicorn.config import Config
from gunicorn.glogging import Logger

cfg = Config()
cfg.set("logconfig_dict", runpy.run_path("gunicorn.conf.py")["logconfig_dict"])
log = Logger(cfg)
uvicornError = logging.getLogger("uvicorn.error")
uvicornError.handlers = log.error_log.handlers  # what uvicorn's gunicorn worker does
uvicornError.setLevel(log.error_log.level)
uvicornError.propagate = False
logging.getLogger("httpx").info("httpx-request-line")  # the root logger stays at WARNING
log.info("info-canary Booting worker")
uvicornError.info("info-canary Application startup complete.")
log.error("error-canary")
"""


def _run(code: str, timeout: int = 300, **extra: str) -> subprocess.CompletedProcess:
    env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "TEMP", "TMP", "HOME", "LANG") if key in os.environ}
    env |= {
        "PYTHONPATH": str(ROOT), "PYTHONIOENCODING": "utf-8", "SECRET_KEY": "test-secret", "LOGTAIL_TOKEN": "",
        "SUPABASE_URL": "http://localhost:1", "SUPABASE_KEY": "test-key",
        "REDIS_HOST": "127.0.0.1", "REDIS_PORT": "1", "REDIS_PASSWORD": "",
    } | extra
    child = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True,
                           encoding="utf-8", timeout=timeout)
    assert child.returncode == 0, child.stderr[-3000:]
    return child


def _assertSplit(child: subprocess.CompletedProcess):
    canaries = lambda text: [line for line in text.splitlines() if "-canary" in line]
    stdout, stderr = canaries(child.stdout), canaries(child.stderr)
    assert stdout and all("error-canary" not in line for line in stdout), child.stdout
    assert len(stderr) == 1 and "error-canary" in stderr[0], child.stderr


def test_celeryLogsBelowErrorToStdout():
    child = _run(CELERY)
    _assertSplit(child)
    assert "Scheduler: Sending due task" in child.stdout and "warning-canary" in child.stdout


def test_celeryStartsWithTheLogtailShipperOn():
    """Production sets LOGTAIL_TOKEN. A dictConfig here flushed Logtail's handler under logging's lock and hung."""
    child = _run(CELERY_WITH_LOGTAIL, timeout=60, LOGTAIL_TOKEN="test-token", LOGTAIL_HOST="http://127.0.0.1:9")
    _assertSplit(child)
    assert "Scheduler: Sending due task" in child.stdout


def test_gunicornAndUvicornLogBelowErrorToStdout():
    pytest.importorskip("fcntl")  # gunicorn runs on Unix only
    child = _run(GUNICORN)
    _assertSplit(child)
    assert "Booting worker" in child.stdout and "Application startup complete." in child.stdout
    assert "httpx-request-line" not in child.stdout + child.stderr
