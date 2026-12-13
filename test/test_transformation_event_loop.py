"""A transformation that waits on the sandbox must not stop the worker answering its other requests (ISS-043).

The fake sandbox run holds until the test releases it, and the test can only release it if the event loop is free to run
the test's own code. A handler that runs the sandbox on the loop holds the loop for the whole run instead, so the run
times out unreleased and the other request is only answered after it.
"""

import asyncio
import os
import threading
import time
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi import FastAPI

HOLD_SECONDS = 3


class _SlowSandbox:
    """A sandbox run that lasts until released, or HOLD_SECONDS."""

    def __init__(self, result):
        self.result = result
        self.started = threading.Event()
        self.release = threading.Event()
        self.released = None

    def __call__(self, *args, **kwargs):
        self.started.set()
        self.released = self.release.wait(HOLD_SECONDS)
        if isinstance(self.result, BaseException):
            raise self.result
        return self.result


async def _whileRunning(sandbox: _SlowSandbox, slow: asyncio.Task, other):
    """Wait for the run to start, call `other`, then let the run finish. Return other's answer and whether it came first."""
    while not sandbox.started.is_set() and not slow.done():
        await asyncio.sleep(0.01)
    answer = await asyncio.wait_for(other(), 1)
    answeredFirst = not slow.done()
    sandbox.release.set()
    return answer, answeredFirst


def _service(monkeypatch, sandbox, code="final_df = df"):
    from api.services import managementService as managementModule
    from api.services import transformationService as serviceModule

    service = object.__new__(serviceModule.TransformationService)
    service._executor = MagicMock(executeAndPreview=sandbox)
    service._agent = MagicMock()
    redisFake = MagicMock()
    redisFake.get.return_value = None  # apply finds no preview, so it runs the code again
    service._redis_client = lambda: redisFake
    approved = {"message_id": "m1", "role": "assistant", "python_code": code, "artifact": {"code": "graph TD", "is_approved": True}}
    later = {"message_id": "m2", "role": "user", "content": "again"}
    service._ensure_transformation = lambda **_kwargs: {"transformation_name": "summary", "messages": [approved, later], "latest_approved_artifact": None}
    service._get_messages_from_db = lambda **_kwargs: [approved, later]
    service._validate_transformation_table_name = lambda **_kwargs: None
    service._save_messages_to_db = lambda **_kwargs: None
    service._write_claimed_table = lambda *_args: None
    service._record_applied_artifact = lambda *_args: None
    monkeypatch.setattr(serviceModule, "updateProjectModifiedAt", lambda *_args: None)
    monkeypatch.setattr(managementModule.managementService, "generateMetadata", lambda **_kwargs: {})
    return service


def _app(monkeypatch, service):
    from api.commons import requireActiveSubscription
    from api.routers import transformations

    monkeypatch.setattr(transformations, "transformationService", service)
    monkeypatch.setattr(transformations, "requireProjectOwner", lambda *_args: None)
    app = FastAPI()
    app.include_router(transformations.router, prefix="/transformations")
    app.dependency_overrides[requireActiveSubscription] = lambda: MagicMock(userId="user_1")

    @app.get("/ping")
    async def ping():
        return {"ok": True}

    return app


@pytest.mark.parametrize(
    ("method", "path", "body", "expected"),
    [
        ("POST", "/transformations/t1/messages/m1?projectId=p1", None, {"data": [{"row": 1}]}),
        ("POST", "/transformations/t1/messages/m1/apply?projectId=p1", None, {"status": "200"}),
        ("POST", "/transformations/t1/rollback?projectId=p1", {"messageId": "m2"}, {"restoredInput": "again"}),
    ],
    ids=["approve", "apply", "rollback"],
)
def test_otherRequestsAreAnsweredWhileATransformationRuns(monkeypatch, method, path, body, expected):
    sandbox = _SlowSandbox(([{"row": 1}], b"parquet"))
    service = _service(monkeypatch, sandbox)
    app = _app(monkeypatch, service)

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            slow = asyncio.create_task(client.request(method, path, json=body))
            ping, answeredFirst = await _whileRunning(sandbox, slow, lambda: client.get("/ping"))
            return ping, answeredFirst, await slow

    ping, answeredFirst, response = asyncio.run(asyncio.wait_for(scenario(), HOLD_SECONDS * 3))

    assert ping.status_code == 200
    assert sandbox.released is True, "the sandbox run held the event loop until it timed out"
    assert answeredFirst
    assert response.status_code == 200, response.text
    assert expected.items() <= response.json().items()
    if "rollback" in path:
        service._agent.invalidateThreadCache.assert_called_once_with("t1")


def test_rollbackBuildsNoAgentJustToClearItsCache(monkeypatch):
    sandbox = _SlowSandbox(([{"row": 1}], b"parquet"))
    sandbox.release.set()
    service = _service(monkeypatch, sandbox)
    service._agent = None
    app = _app(monkeypatch, service)

    async def call():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            return await client.post("/transformations/t1/rollback?projectId=p1", json={"messageId": "m2"})

    assert asyncio.run(call()).status_code == 200
    assert service._agent is None


def test_errorAnswersAreUnchangedWhenTheRunFails(monkeypatch):
    from utils.exceptionHandler import CustomException

    failure = CustomException(ValueError("boom"), statusCode=503, uiMessage="busy", errorCode="SANDBOX_BUSY")
    sandbox = _SlowSandbox(failure)
    sandbox.release.set()
    app = _app(monkeypatch, _service(monkeypatch, sandbox))

    async def call():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            return await client.post("/transformations/t1/messages/m1?projectId=p1")

    response = asyncio.run(call())
    assert response.status_code == 503
    assert response.json()["detail"] == {"status": 503, "message": "busy", "errorCode": "SANDBOX_BUSY"}


class _FakeLlm:
    def __init__(self, toolCalls):
        self.toolCalls = toolCalls
        self.calls = 0

    def bind_tools(self, tools):
        return self

    async def ainvoke(self, messages, config=None):
        from langchain_core.messages import AIMessage

        self.calls += 1
        return AIMessage(content="", tool_calls=[self.toolCalls[min(self.calls, len(self.toolCalls)) - 1]])


_FINAL = {"name": "TransformationAgentResponse", "id": "c1", "args": {"pythonCode": "final_df = 1", "mermaidCode": "graph TD", "userFacingResponse": "ok"}}
_INSPECT = {"name": "inspect_dataset", "id": "c0", "args": {"pythonCode": "print(1)"}}


@pytest.mark.parametrize("toolCalls", [[_FINAL], [_INSPECT, _FINAL]], ids=["validation", "inspection"])
def test_theAgentsSandboxRunsLeaveTheLoopFree(monkeypatch, toolCalls):
    from nubrix.components import transformationExecutor as executorModule
    from nubrix.components.transformationAgent import TransformationAgent
    from utils import llm as llmModule
    from utils.exceptionHandler import CustomException
    from utils.sandboxSlots import SandboxBusyError

    # Busy ends the agent at its first run, whichever it is, so each case makes exactly one run.
    sandbox = _SlowSandbox(SandboxBusyError())
    monkeypatch.setattr(executorModule, "runSandbox", sandbox)
    monkeypatch.setattr(llmModule, "getLangfuseConfig", lambda **kwargs: {})
    agent = TransformationAgent.__new__(TransformationAgent)
    agent.systemPrompt = "{metadata} {user_request}"
    agent.llm = _FakeLlm(toolCalls)

    async def noHistory(*args, **kwargs):
        return []

    monkeypatch.setattr(agent, "_getMessages", noHistory)

    async def tick():
        await asyncio.sleep(0)
        return True

    async def scenario():
        slow = asyncio.create_task(agent.invoke("p1", "t1", "sum it", {}, []))
        _, answeredFirst = await _whileRunning(sandbox, slow, tick)
        with pytest.raises(CustomException) as caught:
            await slow
        return answeredFirst, caught.value

    answeredFirst, error = asyncio.run(asyncio.wait_for(scenario(), HOLD_SECONDS * 3))

    assert sandbox.released is True, "the sandbox run held the event loop until it timed out"
    assert answeredFirst
    assert (error.statusCode, error.errorCode) == (503, "SANDBOX_BUSY")


# The same with the real sandbox: a run, its normaliser and the slot wait. Needs the image's run root (separate uids).
PROJECT = "11111111-2222-4333-8444-555555555555"
inTheImage = pytest.mark.skipif(os.name != "posix" or not os.environ.get("SANDBOX_RUN_ROOT"), reason="needs the built image's sandbox")


@pytest.fixture
def storage(monkeypatch):
    import io

    import polars as pl

    from test.privateStorageFixtures import SERVICE_KEY, FakePrivateStorage

    fake = FakePrivateStorage()
    buffer = io.BytesIO()
    pl.DataFrame({"amount": [1, 2, 3]}).write_parquet(buffer)
    fake.put(PROJECT, "sales.parquet", buffer.getvalue())
    monkeypatch.setenv("SUPABASE_URL", fake.url)
    monkeypatch.setenv("SUPABASE_KEY", SERVICE_KEY)
    monkeypatch.setenv("REDIS_HOST", "127.0.0.1")
    monkeypatch.setenv("REDIS_PORT", "1")
    yield fake
    fake.close()


@inTheImage
def test_approvesWaitingForTheOnlySlotLeaveTheLoopFree(storage, monkeypatch):
    from nubrix.components.transformationExecutor import TransformationExecutor

    monkeypatch.setenv("SANDBOX_MAX_CONCURRENT_RUNS", "1")
    monkeypatch.setenv("SANDBOX_SLOT_WAIT_SECONDS", "60")
    runSeconds = 3
    code = f'import time\ntime.sleep({runSeconds})\nfinal_df = fetch_data_pl(projectId, "sales")'
    service = _service(monkeypatch, None, code)
    service._executor = TransformationExecutor(timeoutSeconds=60)
    app = _app(monkeypatch, service)
    path = f"/transformations/t1/messages/m1?projectId={PROJECT}"

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test", timeout=120) as client:
            started = time.monotonic()
            first = asyncio.create_task(client.post(path))
            second = asyncio.create_task(client.post(path))
            await asyncio.sleep(1)  # one approve is running, the other waits for the slot
            pingStarted = time.monotonic()
            ping = await asyncio.wait_for(client.get("/ping"), 5)
            pingSeconds = time.monotonic() - pingStarted
            bothRunning = not first.done() and not second.done()
            answers = await asyncio.gather(first, second)
            return ping, pingSeconds, bothRunning, answers, time.monotonic() - started

    ping, pingSeconds, bothRunning, answers, totalSeconds = asyncio.run(scenario())

    assert ping.status_code == 200
    assert pingSeconds < 1, pingSeconds
    assert bothRunning
    for answer in answers:
        assert answer.status_code == 200, answer.text
        assert answer.json() == {"data": [{"amount": 1}, {"amount": 2}, {"amount": 3}]}
    # One slot: the second run started only once the first had finished.
    assert totalSeconds >= 2 * runSeconds, totalSeconds
