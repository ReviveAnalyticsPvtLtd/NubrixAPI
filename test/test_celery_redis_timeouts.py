"""A Redis that accepts a connection but never answers makes Celery give up and retry, not wait forever (ISS-068)."""
import re
import socket
import threading
import pytest
from celery.backends.redis import RedisBackend
from nubrix.triggers.celery import celeryApp


@pytest.fixture
def silentRedisUrl():
    server = socket.create_server(("127.0.0.1", 0))  # the kernel completes the handshake; nothing ever replies
    yield f"redis://default:pw@127.0.0.1:{server.getsockname()[1]}"
    server.close()


def test_worker_broker_connection_times_out_on_a_silent_redis(silentRedisUrl):
    errors = []

    def connect():
        with celeryApp.connection_for_read(silentRedisUrl) as connection:
            try:
                connection.connect()
            except Exception as error:
                errors.append(error)

    # A thread, so a regression fails here instead of hanging the suite.
    attempt = threading.Thread(target=connect, daemon=True)
    attempt.start()
    attempt.join(60)
    assert not attempt.is_alive(), "connecting to a Redis that never answers still blocks"
    assert errors and re.search("(?i)timeout|timed out", repr(errors[0]))


def test_result_backend_sockets_have_timeouts(silentRedisUrl):
    params = RedisBackend(app=celeryApp, url=silentRedisUrl).connparams
    assert params["socket_connect_timeout"] == 5
    assert params["socket_timeout"] == 30
