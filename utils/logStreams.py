"""Standard-library logging config that writes records below ERROR to stdout and ERROR and above to stderr.

Railway tags every stderr line as an error, so Celery, gunicorn and uvicorn INFO lines on stderr showed up as
false errors. Celery takes this through its `setup_logging` signal (`routeRootLogger`) and gunicorn through
`gunicorn.conf.py` (`logConfig`).
"""

__all__ = ["logConfig", "routeRootLogger"]

import logging
import sys


def _belowError(record: logging.LogRecord) -> bool:
    return record.levelno < logging.ERROR


def routeRootLogger(level, format: str) -> None:
    """Give the root logger the stdout and stderr handlers, at `level`, without `dictConfig`.

    `dictConfig` flushes and closes every existing handler while it holds logging's module lock. In Celery the app
    is imported first, so with `LOGTAIL_TOKEN` set that includes Logtail's handler, whose flush waits for an upload
    thread that needs the same lock: worker and beat hung at start-up on production.
    """
    plain = logging.Formatter(format)
    # __stdout__/__stderr__: Celery later swaps sys.stdout/sys.stderr for proxies that log, which would loop.
    stdout = logging.StreamHandler(sys.__stdout__)
    stdout.addFilter(_belowError)
    stderr = logging.StreamHandler(sys.__stderr__)
    stderr.setLevel(logging.ERROR)
    root = logging.getLogger()
    for handler in (stdout, stderr):
        handler.setFormatter(plain)
    root.handlers = [stdout, stderr]
    root.setLevel(level)


def logConfig(level, format: str, loggers: tuple[str, ...] = ()) -> dict:
    """A `logging.config.dictConfig` dict for the root logger at `level`, lines in `format`.

    `loggers` get the same two handlers and stop propagating; their levels are left as they are.
    """
    # __stdout__/__stderr__: Celery later swaps sys.stdout/sys.stderr for proxies that log, which would loop.
    return {
        "version": 1,
        "disable_existing_loggers": False,
        "filters": {"belowError": {"()": lambda: _belowError}},
        "formatters": {"plain": {"format": format}},
        "handlers": {
            "stdout": {
                "class": "logging.StreamHandler",
                "stream": "ext://sys.__stdout__",
                "filters": ["belowError"],
                "formatter": "plain",
            },
            "stderr": {
                "class": "logging.StreamHandler",
                "stream": "ext://sys.__stderr__",
                "level": "ERROR",
                "formatter": "plain",
            },
        },
        "root": {"level": level, "handlers": ["stdout", "stderr"]},
        "loggers": {name: {"handlers": ["stdout", "stderr"], "propagate": False} for name in loggers},
    }
