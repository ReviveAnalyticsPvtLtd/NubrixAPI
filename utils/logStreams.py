"""Standard-library logging config that writes records below ERROR to stdout and ERROR and above to stderr.

Railway tags every stderr line as an error, so Celery, gunicorn and uvicorn INFO lines on stderr showed up as
false errors (ISS-003). Celery takes this through its `setup_logging` signal and gunicorn through
`gunicorn.conf.py`.
"""

__all__ = ["logConfig"]

import logging


def _belowError(record: logging.LogRecord) -> bool:
    return record.levelno < logging.ERROR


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
