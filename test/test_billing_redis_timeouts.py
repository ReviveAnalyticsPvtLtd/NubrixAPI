"""The beat guard and the usage spool cannot hang on a Redis that accepts a connection but never answers (ISS-068)."""
import socket
import threading
import pytest
from api.services.billing import billingClient


@pytest.fixture
def silentRedis(monkeypatch):
    server = socket.create_server(("127.0.0.1", 0))  # the kernel completes the handshake; nothing ever replies
    monkeypatch.setenv("REDIS_HOST", "127.0.0.1")
    monkeypatch.setenv("REDIS_PORT", str(server.getsockname()[1]))
    monkeypatch.setenv("REDIS_PASSWORD", "pw")
    yield
    server.close()


def test_billing_redis_client_gives_up_on_a_silent_redis(silentRedis):
    errors = []

    def claim():
        try:
            billingClient.getBillingRedisClient().set("celery-beat:sent:job:minute", "1", nx=True, ex=60)
        except Exception as error:
            errors.append(error)

    # A thread, so a regression fails here instead of hanging the suite.
    attempt = threading.Thread(target=claim, daemon=True)
    attempt.start()
    attempt.join(60)
    assert not attempt.is_alive(), "a Redis that never answers still blocks the billing client"
    assert errors and "timeout" in repr(errors[0]).lower()
