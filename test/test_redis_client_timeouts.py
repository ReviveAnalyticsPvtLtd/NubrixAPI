"""Every Redis client the API and the billing tasks build gives up on a Redis that accepts and never answers."""
import socket
import threading
import time
import pytest
from api.services.adminAuthService import AdminAuthService
from api.services.importJobs import ImportJobs
from api.services.transformationService import TransformationService
from nubrix.triggers.tasks.annualRenewalTask import AnnualRenewalTask
from nubrix.triggers.tasks.pastDueSuspensionTask import PastDueSuspensionTask
from nubrix.triggers.tasks.renewalLifecycleTask import RenewalLifecycleTask

CLIENTS = {
    "adminAuth": lambda: AdminAuthService(client=object()).redisClient,
    "importJobs": lambda: ImportJobs()._redis,
    "transformation": lambda: TransformationService()._redis_client(),
    "annualRenewal": lambda: AnnualRenewalTask().redisClient,
    "pastDueSuspension": lambda: PastDueSuspensionTask().redisClient,
    "renewalLifecycle": lambda: RenewalLifecycleTask().redisClient,
}


@pytest.fixture
def silentRedis(monkeypatch):
    server = socket.create_server(("127.0.0.1", 0), backlog=64)  # the kernel completes the handshake; nothing ever replies
    monkeypatch.setenv("REDIS_HOST", "127.0.0.1")
    monkeypatch.setenv("REDIS_PORT", str(server.getsockname()[1]))
    monkeypatch.setenv("REDIS_PASSWORD", "pw")
    yield
    server.close()


def test_every_redis_client_gives_up_on_a_silent_redis(silentRedis):
    errors = {}

    def call(name, build):
        try:
            build().get("probe")
        except Exception as error:
            errors[name] = error

    # Threads, so a regression fails here instead of hanging the suite.
    attempts = [threading.Thread(target=call, args=item, daemon=True) for item in CLIENTS.items()]
    for attempt in attempts:
        attempt.start()
    deadline = time.monotonic() + 60
    for attempt in attempts:
        attempt.join(max(0, deadline - time.monotonic()))
    stuck = [name for name, attempt in zip(CLIENTS, attempts) if attempt.is_alive()]
    assert not stuck, f"still blocked on a Redis that never answers: {stuck}"
    assert all("timeout" in repr(errors[name]).lower() for name in CLIENTS), errors
