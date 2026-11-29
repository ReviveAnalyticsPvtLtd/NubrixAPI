import os
import sys

# gunicorn puts the app folder on sys.path only after it has read this file.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from utils.logStreams import logConfig  # noqa: E402

# The uvicorn workers copy gunicorn.error's handlers, so this covers their start-up lines too. The root logger stays
# at WARNING as before (it had no handler), so library INFO lines such as httpx's request URLs stay out of the logs.
logconfig_dict = logConfig(
    "WARNING",
    "%(asctime)s [%(process)d] [%(levelname)s] %(message)s",
    loggers=("gunicorn.error",),
)
