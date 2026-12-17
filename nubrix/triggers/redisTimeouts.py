"""Socket timeouts for Celery's Redis broker and result backend, so no Redis call can block a process forever.

Without them a worker that reconnects while Redis is restarting can open a socket that never answers and wait
on it for good: it stops taking tasks and never retries (ISS-068). With them the read fails after a few seconds
and Celery's normal reconnect loop tries again.
"""

# The worker polls with BRPOP 1-second timeouts, so a 10-second read timeout never cuts a healthy reply short.
REDIS_TIMEOUT_SETTINGS = {
    "broker_transport_options": {"socket_connect_timeout": 5, "socket_timeout": 10},
    "redis_socket_connect_timeout": 5,
    "redis_socket_timeout": 30,
}
