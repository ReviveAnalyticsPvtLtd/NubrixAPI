"""The CHART_ENGINE switch in the reporting service: off, shadow and on, with the shadow run's lifecycle."""

import asyncio
import copy
import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import AsyncMock, MagicMock

import pytest
from langchain_core.callbacks import BaseCallbackHandler

import api.services.reportingService as rs
from api.models import GenerateChartInput
from nubrix.components import chartFailureLog
from nubrix.workflows import sqlChartWorkflow
from utils.sandboxSlots import BUSY_MESSAGE, SandboxBusyError

METADATA = {"orders": {"columns": [{"name": "a"}]}}
CARD = {"chartType": "card", "title": "Total", "label": "Total", "data": 5}
PY_RESPONSE = {
    "projectId": "p1", "inputQuery": "q", "metadata": METADATA, "rephrasedQuery": {"rephrasedOutput": "r"},
    "generatedCode": "print(1)", "codeOutput": "{}", "finalOutput": CARD, "debugAttempts": 0,
}
SQL_RESPONSE = {
    "projectId": "p1", "inputQuery": "q", "metadata": METADATA, "rephrasedQuery": {"rephrasedOutput": "r"},
    "generatedCode": '{"nubrixChart":1}', "codeOutput": "{}", "finalOutput": CARD, "debugAttempts": 0,
}
SHADOW_KEYS = {"traceId", "projectId", "parallel", "pythonOk", "sqlOk", "sqlStage", "agreement", "contractErrors"}


class SharedHandler(BaseCallbackHandler):
    """Stands in for the process-wide Langfuse handler."""

    last_trace_id = "shared"


class FakeWorkflow:
    def __init__(self, response=None, error=None, name="workflow"):
        self.response = response
        self.error = error
        self.name = name
        self.calls = []
        self.gate = None
        self.started = threading.Event()

    def invoke(self, inputs, config=None):
        self.calls.append((inputs, config))
        self.started.set()
        if self.gate is not None:
            assert self.gate.wait(10)
        if self.error is not None:
            raise self.error
        return copy.deepcopy(self.response)


class FakeCredit(BaseCallbackHandler):
    made = []

    def __init__(self, userId, operationType):
        super().__init__()
        self.userId = userId
        self.operationType = operationType
        FakeCredit.made.append(self)


class RecordingExecutor:
    """A real two-thread pool that remembers its futures so a test can wait for the shadow run."""

    def __init__(self):
        self.pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="chart-shadow")
        self.futures = []

    def submit(self, fn, *args, **kwargs):
        future = self.pool.submit(fn, *args, **kwargs)
        self.futures.append(future)
        return future

    def shutdown(self, wait=True, *, cancel_futures=False):
        self.pool.shutdown(wait=wait, cancel_futures=cancel_futures)

    def wait(self):
        for future in list(self.futures):
            if not future.cancelled():
                future.result(timeout=20)


class Env:
    def __init__(self, monkeypatch):
        self.monkeypatch = monkeypatch
        FakeCredit.made = []
        self.python = FakeWorkflow(PY_RESPONSE, name="python")
        self.sql = FakeWorkflow(SQL_RESPONSE, name="sql")
        self.built = []
        self.configCalls = []
        self.logs = []
        self.executor = RecordingExecutor()
        self.service = object.__new__(rs.ReportingService)
        self.service.reportingToolWorkflow = self.python
        self.service._getProjectMetadata = AsyncMock(return_value=METADATA)
        monkeypatch.setattr(rs, "updateProjectModifiedAt", lambda *_: None)
        monkeypatch.setattr(rs, "buildSqlChartWorkflow", self.buildSql)
        monkeypatch.setattr(rs, "_sqlWorkflows", {})
        monkeypatch.setattr(rs.threadLocal, "sqlParallelWorkflow", None, raising=False)
        monkeypatch.setattr(rs.threadLocal, "parallelWorkflow", self.python, raising=False)
        monkeypatch.setattr(rs, "CreditTrackingCallback", FakeCredit)
        monkeypatch.setattr(rs, "_shadowExecutor", self.executor)
        monkeypatch.setattr(rs, "_shadowSlots", threading.BoundedSemaphore(4))
        monkeypatch.setattr(rs, "_shadowClosed", threading.Event())
        monkeypatch.setattr("utils.llm.getLangfuseConfig", self.getConfig)
        monkeypatch.setattr(rs.logger, "info", lambda message, *a, **k: self.logs.append(str(message)))
        monkeypatch.setattr(rs.logger, "warning", lambda message, *a, **k: self.logs.append(str(message)))

    def buildSql(self, parallel=False):
        self.built.append(parallel)
        return self.sql

    def getConfig(self, **kwargs):
        self.configCalls.append(kwargs)
        handler = SharedHandler()
        if kwargs.get("perRequestHandler"):
            handler.last_trace_id = f"own-{len(self.configCalls)}"
        return {"callbacks": [handler], "metadata": {"trace_name": kwargs["trace_name"], "langfuse_tags": kwargs.get("tags")}}

    def mode(self, value):
        self.monkeypatch.setenv("CHART_ENGINE", value)

    def chart(self, userId="u1"):
        return asyncio.run(self.service.generateChart(GenerateChartInput(projectId="p1", inputQuery="q"), userId=userId))

    def parallel(self, userId="u1", query="q"):
        return rs.ReportingService._generateSingleChartForParallel(METADATA, "p1", query, userId)

    def shadowLines(self):
        return [json.loads(line[len("chart_shadow "):]) for line in self.logs if line.startswith("chart_shadow ")]

    def free(self):
        """Whether all four shadow permits are free (and puts them back)."""
        taken = 0
        while rs._shadowSlots.acquire(blocking=False):
            taken += 1
        for _ in range(taken):
            rs._shadowSlots.release()
        return taken == 4


@pytest.fixture
def env(monkeypatch):
    return Env(monkeypatch)


# Serving

def test_offUsesPythonOnly(env):
    env.mode("off")
    response = env.chart()
    assert response == PY_RESPONSE
    assert len(env.python.calls) == 1 and env.sql.calls == [] and env.built == []
    assert env.executor.futures == []


def test_missingAndUnknownModeAreOff(env, monkeypatch):
    monkeypatch.delenv("CHART_ENGINE", raising=False)
    env.chart()
    env.mode("bogus")
    env.chart()
    assert len(env.python.calls) == 2 and env.sql.calls == [] and env.executor.futures == []


def test_onUsesSql(env):
    env.mode("on")
    response = env.chart()
    assert response == SQL_RESPONSE
    assert env.python.calls == [] and len(env.sql.calls) == 1
    inputs, config = env.sql.calls[0]
    assert inputs == {"metadata": METADATA, "inputQuery": "q", "projectId": "p1"}
    assert "shadow" not in (config.get("configurable") or {})
    assert env.executor.futures == []


def test_onFailedChartTellsTheUserInPlainWordsAndKeepsTheDetail(env):
    env.mode("on")
    detail = 'Binder Error: Referenced column "unicorn_colour" not found in FROM clause!'
    env.sql.response = {**SQL_RESPONSE, "finalOutput": {"error": detail}, "codeOutput": detail}
    response = env.chart()
    assert response["finalOutput"] == {"response": rs.CHART_FAILED_MESSAGE}
    assert response["codeOutput"] == detail


@pytest.mark.parametrize("message", [BUSY_MESSAGE, sqlChartWorkflow._UNEXPECTED_MESSAGE])
def test_onBusyAndUnexpectedErrorsStayErrors(env, message):
    env.mode("on")
    env.sql.response = {**SQL_RESPONSE, "finalOutput": {"error": message}}
    assert env.chart()["finalOutput"] == {"error": message}


def test_onDoubtIsNotAFailure(env):
    env.mode("on")
    env.sql.response = {**SQL_RESPONSE, "finalOutput": {"response": "Which column did you mean?"}}
    assert env.chart()["finalOutput"] == {"response": "Which column did you mean?"}


@pytest.mark.parametrize("mode", ["off", "shadow"])
def test_pythonServedFailureIsUnchanged(env, mode):
    env.mode(mode)
    env.python.response = {**PY_RESPONSE, "finalOutput": {"error": "bad"}}
    assert env.chart()["finalOutput"] == {"error": "bad"}


def test_modeIsReadPerRequest(env):
    env.mode("on")
    env.chart()
    env.mode("off")
    env.chart()
    env.mode("on")
    env.chart()
    assert [len(env.sql.calls), len(env.python.calls)] == [2, 1]
    assert env.built == [False]  # built once, on first use


def test_onParallelUsesAThreadLocalSqlWorkflow(env):
    env.mode("on")
    response = env.parallel()
    assert env.python.calls == [] and len(env.sql.calls) == 1 and env.built == [True]
    assert response["finalOutput"] == CARD
    assert not {"metadata", "rephrasedQuery", "codeOutput"} & set(response)
    env.parallel()
    assert env.built == [True]

    thread = threading.Thread(target=env.parallel)
    thread.start()
    thread.join()
    assert env.built == [True, True]


# Shadow

def test_shadowServesPythonAndQueuesSql(env):
    env.mode("shadow")
    response = env.chart()
    env.executor.wait()
    assert response == PY_RESPONSE
    assert len(env.python.calls) == 1 and len(env.sql.calls) == 1
    sqlInputs, sqlConfig = env.sql.calls[0]
    assert sqlInputs == {"metadata": METADATA, "inputQuery": "q", "projectId": "p1"}
    assert sqlConfig["configurable"]["shadow"] is True
    assert not any(isinstance(callback, FakeCredit) for callback in sqlConfig["callbacks"])
    shadowCall = env.configCalls[-1]
    assert shadowCall["trace_name"] == "ReportingWorkflowShadow"
    assert shadowCall["tags"] == ["reporting", "shadow"]
    assert shadowCall["perRequestHandler"] is True
    # The Python request keeps the credit callback, once; the shadow never makes one.
    assert len(FakeCredit.made) == 1
    assert any(isinstance(callback, FakeCredit) for callback in env.python.calls[0][1]["callbacks"])


def test_shadowRunsOnItsOwnThreadAndNeverBlocksTheRequest(env):
    env.mode("shadow")
    env.sql.gate = threading.Event()
    names = []
    original = env.sql.invoke

    def invoke(inputs, config=None):
        names.append(threading.current_thread().name)
        return original(inputs, config)

    env.sql.invoke = invoke
    response = env.chart()
    assert response == PY_RESPONSE
    assert env.sql.started.wait(10)
    assert env.shadowLines() == []
    env.sql.gate.set()
    env.executor.wait()
    assert names[0].startswith("chart-shadow")
    assert len(env.shadowLines()) == 1


def test_shadowPoolRunsTwoAtATimeOnItsOwnThreads():
    gate = threading.Event()
    lock = threading.Lock()
    state = {"running": 0, "peak": 0, "names": set()}

    def task():
        with lock:
            state["running"] += 1
            state["peak"] = max(state["peak"], state["running"])
            state["names"].add(threading.current_thread().name)
        gate.wait(10)
        with lock:
            state["running"] -= 1

    # A fresh pool from the module's own factory: the module pool may already be shut down by an earlier test that ran
    # the app's shutdown hook in this process.
    pool = rs._newShadowExecutor()
    try:
        futures = [pool.submit(task) for _ in range(4)]
        deadline = time.time() + 10
        while state["running"] < 2 and time.time() < deadline:
            time.sleep(0.01)
        time.sleep(0.2)  # a third task would have started by now if the pool allowed it
        assert state["running"] == 2
        gate.set()
        for future in futures:
            future.result(timeout=10)
    finally:
        gate.set()
        pool.shutdown(wait=True)
    assert state["peak"] == 2
    assert all(name.startswith("chart-shadow") for name in state["names"])


def test_shadowQueueIsBoundedAtFourPermits():
    semaphore = rs._shadowSlots
    taken = [semaphore.acquire(blocking=False) for _ in range(5)]
    for ok in taken:
        if ok:
            semaphore.release()
    assert taken == [True, True, True, True, False]


def test_shadowQueueFullIsDropped(env):
    env.mode("shadow")
    for _ in range(4):
        assert rs._shadowSlots.acquire(blocking=False)
    response = env.chart()
    assert response == PY_RESPONSE
    assert env.sql.calls == [] and env.executor.futures == []
    lines = env.shadowLines()
    assert len(lines) == 1 and lines[0]["result"] == "dropped_queue"
    assert set(lines[0]) == SHADOW_KEYS | {"result"}
    assert lines[0]["sqlOk"] is None and lines[0]["pythonOk"] is True and lines[0]["projectId"] == "p1"
    for _ in range(4):
        rs._shadowSlots.release()


def test_shadowLogLine(env):
    env.mode("shadow")
    env.chart()
    env.executor.wait()
    (line,) = env.shadowLines()
    assert set(line) == SHADOW_KEYS
    assert line == {
        "traceId": "own-2", "projectId": "p1", "parallel": False, "pythonOk": True, "sqlOk": True,
        "sqlStage": None, "agreement": "match", "contractErrors": 0,
    }
    assert env.free()


def test_shadowLogLineDisagreementAndContractErrors(env):
    env.mode("shadow")
    env.sql.response = {**SQL_RESPONSE, "finalOutput": {"chartType": "card", "title": "Total", "label": "L", "data": 6}}
    env.chart()
    env.executor.wait()
    env.sql.response = {**SQL_RESPONSE, "finalOutput": {"chartType": "card", "label": "L", "data": 5}}
    env.chart()
    env.executor.wait()
    first, second = env.shadowLines()
    assert first["agreement"] == "differ" and first["contractErrors"] == 0
    assert second["agreement"] == "match" and second["contractErrors"] == 1


def test_shadowLogLineWhenPythonFailed(env):
    env.mode("shadow")
    env.python.response = {**PY_RESPONSE, "finalOutput": {"error": "bad"}}
    env.chart()
    env.executor.wait()
    (line,) = env.shadowLines()
    assert line["pythonOk"] is False and line["sqlOk"] is True and line["agreement"] is None


def test_shadowSqlFailureIsLoggedWithItsStage(env):
    env.mode("shadow")
    env.sql.response = {**SQL_RESPONSE, "finalOutput": {"error": 'Binder Error: column "secret_column" not found'}}
    env.chart()
    env.executor.wait()
    (line,) = env.shadowLines()
    assert line["sqlOk"] is False and line["sqlStage"] == "failed" and line["agreement"] is None and line["contractErrors"] is None
    assert "secret_column" not in json.dumps(line)
    assert "result" not in line


@pytest.mark.parametrize("busy", ["response", "raised", "wrapped"])
def test_shadowBusyIsDropped(env, busy):
    env.mode("shadow")
    if busy == "response":
        env.sql.response = {**SQL_RESPONSE, "finalOutput": {"error": BUSY_MESSAGE}}
    elif busy == "raised":
        env.sql.error = SandboxBusyError()
    else:
        error = RuntimeError("503")
        error.errorCode = "SANDBOX_BUSY"
        env.sql.error = error
    response = env.chart()
    env.executor.wait()
    assert response == PY_RESPONSE
    (line,) = env.shadowLines()
    assert line["result"] == "dropped_busy" and line["sqlOk"] is None and line["sqlStage"] is None
    assert set(line) == SHADOW_KEYS | {"result"}
    assert env.free()


def test_shadowWhoseGroundingIsBusyIsLoggedAsDroppedBusy(env, monkeypatch):
    from test.test_sql_chart_workflow import Harness

    harness = Harness(monkeypatch)
    harness.schemas.side_effect = SandboxBusyError()
    metadata = {"orders": {"columns": [{"name": "a"}, {"name": "b"}]}, "old": {"columns": [{"name": "z"}]}}

    class Real:
        def invoke(self, inputs, config=None):
            return harness.graph.invoke(inputs, config=config)

    env.sql = Real()
    env.service._getProjectMetadata = AsyncMock(return_value=metadata)
    env.mode("shadow")
    env.chart()
    env.executor.wait()
    (line,) = env.shadowLines()
    assert line["result"] == "dropped_busy" and line["sqlOk"] is None
    assert harness.schemas.call_args.kwargs["leaveHeadroom"] is True
    harness.generator.invoke.assert_not_called()


def _shadowThroughTheRealWorkflow(env, monkeypatch):
    """The shadow runs the real SQL workflow graph (stubbed chains and sandbox) behind the service's own config."""
    from test.test_sql_chart_workflow import Harness

    harness = Harness(monkeypatch)
    harness.schemas.return_value = {}

    class Real:
        def invoke(self, inputs, config=None):
            return harness.graph.invoke(inputs, config=config)

    env.sql = Real()
    env.mode("shadow")
    return harness


@pytest.mark.parametrize("stage", ["model", "check", "bind", "run", "timeout", "build"])
def test_shadowLineCarriesTheFailureStage(env, monkeypatch, stage):
    from nubrix.components.chartEngine import ChartFailure

    harness = _shadowThroughTheRealWorkflow(env, monkeypatch)
    if stage == "model":
        harness.generator.invoke.return_value = "not a request"
        harness.repair.invoke.return_value = "still not a request"
    else:
        harness.render.side_effect = ChartFailure(stage, f'Secret Corp "secret_column" {stage} failed')
    env.chart()
    env.executor.wait()
    (line,) = env.shadowLines()
    assert line["sqlOk"] is False and line["sqlStage"] == stage
    assert "result" not in line and "Secret" not in json.dumps(line) and "secret_column" not in json.dumps(line)
    (record,) = harness.failureRecords()
    assert record["stage"] == stage and record["shadow"] is True
    assert env.free()


@pytest.mark.parametrize("where", ["grounding", "run", "wrappedRun"])
def test_aBusyShadowLogsOnlyItsShadowLine(env, monkeypatch, where):
    harness = _shadowThroughTheRealWorkflow(env, monkeypatch)
    error = SandboxBusyError()
    if where == "wrappedRun":
        error = RuntimeError("503")
        error.errorCode = "SANDBOX_BUSY"
    if where == "grounding":
        harness.schemas.side_effect = error
    else:
        harness.render.side_effect = error
    response = env.chart()
    env.executor.wait()
    assert response == PY_RESPONSE
    (line,) = env.shadowLines()
    assert line["result"] == "dropped_busy" and line["sqlOk"] is None and line["sqlStage"] is None
    assert harness.failureRecords() == []
    assert not [entry for entry in env.logs if entry.startswith("chart_failure ")]
    assert env.free()


@pytest.mark.parametrize("error", [RuntimeError("quota for key 12345 exceeded"), ValueError("secret value"), KeyError("k")])
def test_shadowCatchesEveryErrorAndReleasesItsPermit(env, error):
    env.mode("shadow")
    env.sql.error = error
    response = env.chart()
    env.executor.wait()
    assert response == PY_RESPONSE
    (line,) = env.shadowLines()
    assert line["sqlOk"] is False and line["sqlStage"] == type(error).__name__ and line["agreement"] is None
    assert set(line) == SHADOW_KEYS
    assert "12345" not in json.dumps(line) and "secret" not in json.dumps(line)
    assert env.free()


def test_shadowCatchesAnErrorInTheConfig(env, monkeypatch):
    env.mode("shadow")

    def getConfig(**kwargs):
        if kwargs.get("perRequestHandler"):
            raise RuntimeError("langfuse is down")
        return {"callbacks": [SharedHandler()]}

    monkeypatch.setattr("utils.llm.getLangfuseConfig", getConfig)
    response = env.chart()
    env.executor.wait()
    assert response == PY_RESPONSE
    (line,) = env.shadowLines()
    assert line["sqlOk"] is False and line["sqlStage"] == "RuntimeError"
    assert env.free()


def test_shadowCannotSubmitReleasesItsPermit(env):
    env.mode("shadow")

    class Broken:
        def submit(self, *args, **kwargs):
            raise RuntimeError("cannot schedule new futures after shutdown")

    env.monkeypatch.setattr(rs, "_shadowExecutor", Broken())
    response = env.chart()
    assert response == PY_RESPONSE
    assert env.free()


def test_shadowLogFailureStillReleasesThePermit(env):
    env.mode("shadow")

    def broken(message, *a, **k):
        if str(message).startswith("chart_shadow"):
            raise OSError("log sink gone")
        env.logs.append(str(message))

    env.monkeypatch.setattr(rs.logger, "info", broken)
    response = env.chart()
    env.executor.wait()  # the pool thread swallowed the error; it never reaches the future either
    assert response == PY_RESPONSE
    assert env.free()


def test_shadowParallel(env):
    env.mode("shadow")
    response = env.parallel()
    env.executor.wait()
    assert response["finalOutput"] == CARD and len(env.python.calls) == 1
    assert env.built == [True]
    (line,) = env.shadowLines()
    assert line["parallel"] is True and line["agreement"] == "match" and set(line) == SHADOW_KEYS
    shadowConfig = env.sql.calls[0][1]
    assert shadowConfig["configurable"]["shadow"] is True
    assert env.configCalls[-1]["trace_name"] == "ReportingWorkflowShadow"
    assert len(FakeCredit.made) == 1  # the served Python request only


def test_shadowIsNotQueuedWhenThePythonRequestRaises(env):
    env.mode("shadow")
    env.python.error = RuntimeError("python broke")
    with pytest.raises(Exception):
        env.chart()
    assert env.executor.futures == [] and env.shadowLines() == []


# Credits and Langfuse handlers

def test_onAttachesCreditsOnceAndAPerRequestHandler(env):
    env.mode("on")
    env.chart(userId="u7")
    (credit,) = FakeCredit.made
    assert (credit.userId, credit.operationType) == ("u7", "reporting_query")
    callbacks = env.sql.calls[0][1]["callbacks"]
    assert sum(isinstance(callback, FakeCredit) for callback in callbacks) == 1
    call = env.configCalls[0]
    assert call["trace_name"] == "ReportingWorkflow" and call["tags"] == ["reporting", "generateChart"]
    assert call["projectId"] == "p1" and call["userId"] == "u7" and call["perRequestHandler"] is True


def test_onWithoutAUserAttachesNoCredits(env):
    env.mode("on")
    env.chart(userId=None)
    assert FakeCredit.made == []


def test_onParallelAttachesCreditsOnceAndAPerRequestHandler(env):
    env.mode("on")
    env.parallel(userId="u7")
    assert len(FakeCredit.made) == 1
    call = env.configCalls[0]
    assert call["trace_name"] == "ParallelReportingWorkflow" and call["tags"] == ["reporting", "parallelChart"]
    assert call["perRequestHandler"] is True


def test_pythonPathKeepsTheSharedHandler(env):
    env.mode("off")
    env.chart()
    env.parallel()
    assert all("perRequestHandler" not in call for call in env.configCalls)


def test_twoConcurrentSqlRunsLogTheirOwnTraceIds(monkeypatch):
    """Every chain start overwrites a handler's last_trace_id; two runs sharing one handler would log the same id."""
    import utils.llm as llm

    inFormat = threading.Barrier(2, timeout=10)
    inEvaluate = threading.Barrier(2, timeout=10)
    handlers = []
    counter = iter(range(1000))

    class OverwritingHandler(BaseCallbackHandler):
        def __init__(self):
            super().__init__()
            self.ids = []
            self.last_trace_id = None
            handlers.append(self)

        def on_chain_start(self, serialized, inputs, **kwargs):
            self.last_trace_id = f"trace-{next(counter)}"
            self.ids.append(self.last_trace_id)
            if kwargs.get("name") == "format":
                inFormat.wait()

    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk")
    monkeypatch.setattr(llm, "CallbackHandler", OverwritingHandler)
    monkeypatch.setattr(llm, "_langfuse_handler", None)

    generator = MagicMock()
    generator.invoke.return_value = json.dumps(
        {"chartType": "bar", "title": "T", "sql": 'SELECT "a" FROM "orders"', "encoding": {"x": "a", "y": ["a"]}}
    )
    rephraser = MagicMock()
    rephraser.invoke.return_value = {"rephrasedOutput": "plan", "doubt": None}
    chains = {"sqlChartGeneratorPrompt": generator, "sqlChartRepairPrompt": MagicMock()}
    monkeypatch.setattr(sqlChartWorkflow, "buildLlmChain", lambda section, prompt, **kw: chains[prompt])
    rephraserClass = MagicMock()
    rephraserClass.return_value.getQueryRephraserChain.return_value = rephraser
    monkeypatch.setattr(sqlChartWorkflow, "QueryRephaser", rephraserClass)
    monkeypatch.setattr(sqlChartWorkflow, "tableSchemas", MagicMock(return_value={}))
    monkeypatch.setattr(sqlChartWorkflow, "REPLManager", MagicMock())

    # A full sandbox ends a run at once, with a single failure log.
    def busy(*args, **kwargs):
        inEvaluate.wait()
        raise SandboxBusyError()

    monkeypatch.setattr(sqlChartWorkflow, "renderChartRequest", busy)
    logs = []
    monkeypatch.setattr(chartFailureLog.logger, "warning", lambda message, *a, **k: logs.append(message))
    monkeypatch.setattr(rs, "updateProjectModifiedAt", lambda *_: None)
    monkeypatch.setattr(rs, "_sqlWorkflows", {})
    monkeypatch.setenv("CHART_ENGINE", "on")
    service = object.__new__(rs.ReportingService)
    service._getProjectMetadata = AsyncMock(return_value={"orders": {"columns": [{"name": "a"}]}})

    async def both():
        details = GenerateChartInput(projectId="p1", inputQuery="q")
        return await asyncio.gather(service.generateChart(details, userId=None), service.generateChart(details, userId=None))

    first, second = asyncio.run(both())
    assert first["finalOutput"] == {"error": BUSY_MESSAGE} and second["finalOutput"] == {"error": BUSY_MESSAGE}
    records = [json.loads(line[len("chart_failure "):]) for line in logs if line.startswith("chart_failure ")]
    assert len(records) == 2
    traceIds = [record["traceId"] for record in records]
    assert traceIds[0] != traceIds[1]
    assert len(handlers) == 2
    for traceId in traceIds:
        assert sum(traceId in handler.ids for handler in handlers) == 1


# Parallel failure card

@pytest.mark.parametrize("engine", ["off", "on"])
def test_parallelErrorBecomesFailureCard(env, engine):
    env.mode(engine)
    failing = {"finalOutput": {"error": "Conversion Error: Could not convert string 'zebra' to INT32\nLINE 2: SELECT 'zebra'"}, "generatedCode": "x"}
    (env.python if engine == "off" else env.sql).response = failing
    response = env.parallel(query="how many?")
    assert response == {
        "finalOutput": {
            "chartType": "card", "title": "Chart: how many?", "label": "Couldn't build this from your data.",
            "xLabels": "Status", "yLabels": "Value", "data": "Error/No data",
        },
        "generatedCode": "# Failed to generate code for: how many?\n# Error: Couldn't build this from your data.",
    }


def test_parallelPythonFailureIsLoggedRedactedAndKeptOffTheCard(env):
    env.mode("off")
    error = 'Binder Error: Table "orders" does not have a column named "secret_column"; did you mean "old"?'
    env.python.response = {"finalOutput": {"error": error}, "generatedCode": "x"}
    metadata = {"orders": {"columns": [{"name": "a"}]}, "old": {"isActive": False, "columns": [{"name": "z"}]}}
    response = rs.ReportingService._generateSingleChartForParallel(metadata, "p1", "q", "u1")
    assert "orders" not in json.dumps(response) and "Binder" not in json.dumps(response)
    assert env.logs == [
        'Parallel chart failed for project p1: Binder Error: Table "orders" does not have a column named "?"; did you mean "?"?'
    ]


@pytest.mark.parametrize("engine", ["off", "on"])
def test_parallelBusyCardSaysTheSystemWasBusy(env, engine):
    env.mode(engine)
    (env.python if engine == "off" else env.sql).response = {"finalOutput": {"error": BUSY_MESSAGE}}
    response = env.parallel(query="q")
    assert response["finalOutput"]["data"] == "Error/No data"
    assert response["finalOutput"]["label"] == "The system was busy. Please try again."
    assert response["generatedCode"] == "# Failed to generate code for: q\n# Error: The system was busy. Please try again."


def test_parallelExceptionCardHidesTheException(env):
    env.mode("off")
    env.python.error = RuntimeError("boom")
    response = env.parallel(query="q")
    assert response["finalOutput"]["label"] == "Something went wrong. Please try again."
    assert response["generatedCode"] == "# Failed to generate code for: q\n# Error: Something went wrong. Please try again."
    assert response["finalOutput"]["data"] == "Error/No data"


def test_parallelFailureStillQueuesTheShadow(env):
    env.mode("shadow")
    env.python.response = {"finalOutput": {"error": "bad"}}
    response = env.parallel()
    env.executor.wait()
    assert response["finalOutput"]["data"] == "Error/No data"
    (line,) = env.shadowLines()
    assert line["pythonOk"] is False and line["parallel"] is True


# Off is today's behaviour

def _legacyGenerateChart(service, chartDetails, userId):
    """generateChart as it was before the switch (6539c2f), kept here to compare calls and responses."""
    from utils.llm import getLangfuseConfig

    reportConfig = getLangfuseConfig(
        trace_name="ReportingWorkflow", projectId=chartDetails.projectId, userId=userId,
        tags=["reporting", "generateChart"],
    )
    if userId:
        reportConfig.setdefault("callbacks", []).append(rs.CreditTrackingCallback(userId=userId, operationType="reporting_query"))
    metadata = asyncio.run(service._getProjectMetadata(chartDetails.projectId))
    response = service.reportingToolWorkflow.invoke(
        {"metadata": metadata, "inputQuery": chartDetails.inputQuery, "projectId": chartDetails.projectId},
        config=reportConfig or None,
    )
    rs.updateProjectModifiedAt(chartDetails.projectId)
    return response


def _legacyParallel(metadata, projectId, query, userId):
    """_generateSingleChartForParallel as it was before the switch, but for the reason on a failed chart's card."""
    from utils.llm import getLangfuseConfig

    try:
        workflow = rs.threadLocal.parallelWorkflow
        reportConfig = getLangfuseConfig(
            trace_name="ParallelReportingWorkflow", projectId=projectId, userId=userId, tags=["reporting", "parallelChart"],
        )
        if userId:
            reportConfig.setdefault("callbacks", []).append(rs.CreditTrackingCallback(userId=userId, operationType="reporting_query"))
        response = workflow.invoke({"metadata": metadata, "inputQuery": query, "projectId": projectId}, config=reportConfig or None)
        _ = response.pop("metadata", None)
        _ = response.pop("rephrasedQuery", None)
        _ = response.pop("codeOutput", None)
        return response
    except Exception:
        reason = "Something went wrong. Please try again."
        return {
            "finalOutput": {"chartType": "card", "title": f"Chart: {query}", "label": reason, "xLabels": "Status", "yLabels": "Value", "data": "Error/No data"},
            "generatedCode": f"# Failed to generate code for: {query}\n# Error: {reason}",
        }


def _trace(env):
    """What a run did: the config requests, the credit callbacks made, and each invoke's inputs and callback types."""
    return {
        "configs": copy.deepcopy(env.configCalls),
        "credits": [(c.userId, c.operationType) for c in FakeCredit.made],
        "invokes": [
            (inputs, [type(cb).__name__ for cb in (config or {}).get("callbacks", [])], (config or {}).get("metadata"))
            for inputs, config in env.python.calls
        ],
    }


def _reset(env):
    env.configCalls.clear()
    env.python.calls.clear()
    FakeCredit.made = []


@pytest.mark.parametrize("userId", ["u1", None])
def test_offIsByteForByteTheOldGenerateChart(env, userId):
    env.mode("off")
    new = env.chart(userId=userId)
    newTrace = _trace(env)
    _reset(env)
    old = _legacyGenerateChart(env.service, GenerateChartInput(projectId="p1", inputQuery="q"), userId)
    assert json.dumps(new, sort_keys=True) == json.dumps(old, sort_keys=True)
    assert newTrace == _trace(env)
    assert env.built == [] and env.executor.futures == []


@pytest.mark.parametrize("userId", ["u1", None])
@pytest.mark.parametrize("failure", [False, True])
def test_offIsByteForByteTheOldParallelPath(env, userId, failure):
    env.mode("off")
    if failure:
        env.python.error = RuntimeError("boom")
    new = env.parallel(userId=userId)
    newTrace = _trace(env)
    _reset(env)
    old = _legacyParallel(METADATA, "p1", "q", userId)
    assert json.dumps(new, sort_keys=True) == json.dumps(old, sort_keys=True)
    assert newTrace == _trace(env)
    assert env.built == [] and env.executor.futures == []


# getLangfuseConfig: a handler of its own only when asked

def test_getLangfuseConfigPerRequestHandlerIsNewEachTime(monkeypatch):
    import utils.llm as llm

    class Handler(BaseCallbackHandler):
        pass

    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk")
    monkeypatch.setattr(llm, "CallbackHandler", Handler)
    monkeypatch.setattr(llm, "_langfuse_handler", None)
    shared = [llm.getLangfuseConfig(trace_name="ReportingWorkflow")["callbacks"][0] for _ in range(2)]
    own = [llm.getLangfuseConfig(trace_name="ReportingWorkflow", tags=["t"], perRequestHandler=True) for _ in range(2)]
    assert shared[0] is shared[1] is llm.getLangfuseHandler()
    assert own[0]["callbacks"][0] is not own[1]["callbacks"][0]
    assert own[0]["callbacks"][0] is not shared[0]
    assert own[0]["metadata"]["trace_name"] == "ReportingWorkflow" and own[0]["metadata"]["langfuse_tags"] == ["t"]


def test_getLangfuseConfigWithoutKeysIsEmpty(monkeypatch):
    import utils.llm as llm

    monkeypatch.delenv("LANGFUSE_PUBLIC_KEY", raising=False)
    monkeypatch.delenv("LANGFUSE_SECRET_KEY", raising=False)
    monkeypatch.setattr(llm, "_langfuse_handler", None)
    assert llm.getLangfuseConfig(trace_name="x") == {}
    assert llm.getLangfuseConfig(trace_name="x", perRequestHandler=True) == {}


# Copy cost: nothing paid by a dropped run, nothing on the event loop

def _countCopies(env):
    """Records, per deepcopy call made by the reporting service, whether it ran inside an event loop."""
    calls = []
    original = copy.deepcopy

    def recording(value, *args, **kwargs):
        if sys._getframe(1).f_globals.get("__name__") != "api.services.reportingService":
            return original(value, *args, **kwargs)
        try:
            asyncio.get_running_loop()
            onLoop = True
        except RuntimeError:
            onLoop = False
        calls.append(onLoop)
        return original(value, *args, **kwargs)

    env.monkeypatch.setattr(rs.copy, "deepcopy", recording)
    return calls


def test_droppedShadowMakesNoCopy(env):
    env.mode("shadow")
    for _ in range(4):
        assert rs._shadowSlots.acquire(blocking=False)
    calls = _countCopies(env)
    env.chart()
    assert calls == []
    assert env.shadowLines()[0]["result"] == "dropped_queue"
    for _ in range(4):
        rs._shadowSlots.release()


def test_singleChartShadowCopyIsMadeOffTheEventLoop(env):
    env.mode("shadow")
    calls = _countCopies(env)
    env.chart()
    env.executor.wait()
    assert calls == [False]
    assert len(env.shadowLines()) == 1


def test_shadowRunsOnACopyOfTheServedChart(env):
    env.mode("shadow")
    seen = []
    env.python.response = copy.deepcopy(PY_RESPONSE)
    original = rs._runShadow

    def spy(parallel, projectId, userId, metadata, query, pythonOutput):
        seen.append(pythonOutput)
        return original(parallel, projectId, userId, metadata, query, pythonOutput)

    env.monkeypatch.setattr(rs, "_runShadow", spy)
    served = env.python.response["finalOutput"]
    env.python.invoke = lambda inputs, config=None: {"finalOutput": served}
    env.chart()
    env.executor.wait()
    assert seen[0] == served and seen[0] is not served


# One mode per batch

def _runBatch(env, startMode, flipTo, queries=("q1", "q2", "q3")):
    """Runs generateChartsInParallel for real, flipping the env var after the batch started. Returns once the charts are done."""
    env.mode(startMode)
    env.monkeypatch.setattr(rs, "buildParallelReportingWorkflow", lambda: env.python)
    env.service._fetchJson = AsyncMock(return_value={"insights": []})
    env.service._projectMetadataUrl = lambda projectId, fileName="metadata.json": fileName
    stop = RuntimeError("stop after the charts")
    env.service.client = MagicMock()
    env.service.client.storage.from_.side_effect = stop

    def workers():
        env.mode(flipTo)  # runs after the batch read its mode and before its pool starts
        return 2

    env.monkeypatch.setattr("utils.sizing.parallel_chart_workers", workers)
    from api.models import GenerateChartsInParallel

    details = GenerateChartsInParallel(projectId="p1", inputQueries=list(queries))
    with pytest.raises(Exception):
        asyncio.run(env.service.generateChartsInParallel(details, userId="u1"))


def test_parallelBatchIsServedByTheModeReadAtItsStart(env):
    _runBatch(env, "on", "off")
    assert len(env.sql.calls) == 3 and env.python.calls == []
    assert not [c for c in env.sql.calls if "Error/No data" in str(c)]


def test_parallelBatchKeepsPythonWhenModeFlipsToOn(env):
    _runBatch(env, "off", "on")
    assert len(env.python.calls) == 3 and env.sql.calls == [] and env.built == []


def test_parallelHelpersTakeTheModeFromTheirCaller(env):
    env.mode("off")
    env.monkeypatch.setattr(rs.threadLocal, "parallelWorkflow", None, raising=False)
    result = {}

    def work():
        rs.initParallelWorkflow("on")
        result["chart"] = rs.ReportingService._generateSingleChartForParallel(METADATA, "p1", "q", "u1", "on")

    thread = threading.Thread(target=work)
    thread.start()
    thread.join()
    assert result["chart"]["finalOutput"] == CARD
    assert len(env.sql.calls) == 1 and env.python.calls == []


@pytest.mark.parametrize("mode", ["on", "off"])
def test_buildingABatchWorkflowMutesOnlyTheThreadThatBuilds(monkeypatch, mode):
    """The build's own lines are noise, but `logger.disable` is process-wide: it also dropped the chart_failure and
    chart_shadow lines other threads wrote during a build, and the cutover is decided from those lines."""
    import uuid
    from pathlib import Path

    marker = uuid.uuid4().hex
    building, finish = threading.Event(), threading.Event()

    def build(*args, **kwargs):
        rs.logger.info(f"build noise before {marker}")
        building.set()
        finish.wait(10)
        rs.logger.info(f"build noise after {marker}")
        return object()

    # The real logger and its sinks: `env` would replace its methods.
    monkeypatch.setattr(rs, "buildSqlChartWorkflow", build)
    monkeypatch.setattr(rs, "buildParallelReportingWorkflow", build)

    def work():
        rs.initParallelWorkflow(mode)
        rs.logger.info(f"the builder's next line {marker}")

    thread = threading.Thread(target=work)
    thread.start()
    assert building.wait(10)
    rs.logger.warning(f"chart_shadow from another thread {marker}")
    finish.set()
    thread.join(10)

    written = "".join(path.read_text(encoding="utf-8", errors="replace") for path in sorted(Path("logs").glob("runLogs*.log")))
    kept = [line.rpartition(" - ")[2].replace(f" {marker}", "") for line in written.splitlines() if marker in line]
    assert sorted(kept) == ["chart_shadow from another thread", "the builder's next line"]


# Shutdown

def _startFourShadowRuns(env):
    """Two runs hold the pool's workers at a gate, two wait in its queue. All four permits are taken."""
    env.mode("shadow")
    env.sql.gate = threading.Event()
    for _ in range(4):
        env.chart()
    deadline = time.time() + 10
    while len(env.sql.calls) < 2 and time.time() < deadline:
        time.sleep(0.01)
    assert len(env.sql.calls) == 2


def test_shutdownCancelsQueuedShadowRunsAndReturnsTheirPermits(env):
    _startFourShadowRuns(env)
    assert not env.free()
    rs.shutdownShadow()
    assert [line for line in env.logs if line.startswith("chart_shadow_shutdown")] == ['chart_shadow_shutdown {"cancelled": 2}']
    assert sum(future.cancelled() for future in env.executor.futures) == 2
    # The two queued permits are back at once; the running two come back when they finish.
    taken = 0
    while rs._shadowSlots.acquire(blocking=False):
        taken += 1
    for _ in range(taken):
        rs._shadowSlots.release()
    assert taken == 2
    env.sql.gate.set()
    env.executor.wait()
    assert env.free()
    assert len(env.shadowLines()) == 2 and len(env.sql.calls) == 2


def test_shutdownIsSafeToCallTwiceAndWithNothingQueued(env):
    rs.shutdownShadow()
    rs.shutdownShadow()
    assert [line for line in env.logs if line.startswith("chart_shadow_shutdown")] == []
    assert env.free()


def test_offModeLogsNothingAtShutdown(env):
    env.mode("off")
    env.chart()
    env.parallel()
    rs.shutdownShadow()
    assert env.logs == []


def test_shadowAfterShutdownIsDroppedAndNothingIsRaised(env):
    env.mode("shadow")
    rs.shutdownShadow()
    response = env.chart()
    assert response == PY_RESPONSE
    assert env.sql.calls == []
    (line,) = env.shadowLines()
    assert line["result"] == "dropped_shutdown" and line["sqlOk"] is None and line["pythonOk"] is True
    assert env.free()
    parallel = env.parallel()
    assert parallel["finalOutput"] == CARD
    assert [item["result"] for item in env.shadowLines()] == ["dropped_shutdown", "dropped_shutdown"]
    assert env.free()


def test_theAppCallsShutdownShadowOnShutdown():
    """main.py needs the full environment to import, so read its source: a shutdown hook must call shutdownShadow."""
    import ast
    import pathlib

    tree = ast.parse((pathlib.Path(rs.__file__).resolve().parents[2] / "main.py").read_text(encoding="utf-8"))
    hooks = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.AsyncFunctionDef)
        and any("on_event" in ast.unparse(d) and "shutdown" in ast.unparse(d) for d in node.decorator_list)
    ]
    assert hooks and any("shutdownShadow" in ast.unparse(hook) for hook in hooks)


# A sandbox cap below 2 leaves a shadow no headroom ever

from test.test_shadow_headroom import flock  # noqa: E402,F401


def test_aSandboxCapBelowTwoWarnsOnceAndDropsEveryShadowAsBusy(env, monkeypatch, flock, tmp_path):  # noqa: F811
    from utils import sandboxSlots

    monkeypatch.setattr(sandboxSlots, "_shadowDisabledWarned", False)
    harness = _shadowThroughTheRealWorkflow(env, monkeypatch)
    harness.schemas.side_effect = lambda *args, **kwargs: sandboxSlots.requireHeadroom(str(tmp_path), 1)
    for _ in range(3):
        assert env.chart() == PY_RESPONSE
        env.executor.wait()
    assert [line["result"] for line in env.shadowLines()] == ["dropped_busy"] * 3
    logged = harness.logs + env.logs
    assert [line for line in logged if line.startswith("chart_shadow_disabled")] == ['chart_shadow_disabled {"reason": "sandbox cap below 2"}']
    assert harness.failureRecords() == []
    assert env.free()



# The shadow seam: the service, the real SQL workflow graph, real grounding and the real sandbox manager


def _realSqlWorkflowBehindTheService(env, monkeypatch):
    """Only the model chains, the stored-table read and the sandbox child are stubbed."""
    import io

    import pyarrow as pa

    from test.test_shadow_headroom import ZsetRedis
    from test.test_sql_chart_workflow import MODEL_TEXT
    from utils import codeExecutor, sandboxRunner, tableSchemas

    rephraser = MagicMock()
    rephraser.invoke.return_value = {"rephrasedOutput": "plan", "doubt": None}
    rephraserClass = MagicMock()
    rephraserClass.return_value.getQueryRephraserChain.return_value = rephraser
    generator = MagicMock()
    generator.invoke.return_value = MODEL_TEXT
    monkeypatch.setattr(sqlChartWorkflow, "QueryRephaser", rephraserClass)
    monkeypatch.setattr(sqlChartWorkflow, "ParallelQueryRephaser", rephraserClass)
    monkeypatch.setattr(sqlChartWorkflow, "buildLlmChain", lambda section, prompt, **kw: generator)
    monkeypatch.setattr(rs, "buildSqlChartWorkflow", sqlChartWorkflow.buildSqlChartWorkflow)

    schemaReads = []

    def storedTableSchema(projectId, tableName, **kwargs):
        schemaReads.append((projectId, tableName, kwargs))
        return pa.schema([("a", pa.string()), ("b", pa.int64())])

    monkeypatch.setattr(tableSchemas, "storedTableSchema", storedTableSchema)
    monkeypatch.setattr(tableSchemas, "_client", lambda: (_ for _ in ()).throw(ConnectionError("no redis")))

    rows = pa.table({"a": ["x"], "total": [3]})
    sink = io.BytesIO()
    with pa.ipc.new_stream(sink, rows.schema) as writer:
        writer.write_table(rows)
    sandboxRuns = []

    def runSqlSandbox(**kwargs):
        sandboxRuns.append(kwargs)
        return sandboxRunner.SandboxResult('{"ok": true, "truncated": false, "rows": 1}', "", 0, sink.getvalue(), None, None)

    monkeypatch.setattr(codeExecutor, "runSqlSandbox", runSqlSandbox)
    monkeypatch.setattr(codeExecutor.creditService, "_redis", lambda: ZsetRedis())
    return schemaReads, sandboxRuns


def test_shadowServiceRunReachesTheRealWorkflowWithHeadroom(env, monkeypatch):
    schemaReads, sandboxRuns = _realSqlWorkflowBehindTheService(env, monkeypatch)
    env.mode("shadow")
    assert env.chart() == PY_RESPONSE
    env.executor.wait()
    (line,) = env.shadowLines()
    assert line["sqlOk"] is True and line["contractErrors"] == 0 and "result" not in line
    assert schemaReads == [("p1", "orders", {"leaveHeadroom": True})]
    [run] = sandboxRuns
    assert run["slotWaitSeconds"] == 0 and run["requireHeadroom"] is True
    assert env.free()

    # The same graph served (on mode) waits as before and asks for no headroom.
    schemaReads.clear()
    sandboxRuns.clear()
    env.mode("on")
    served = env.chart()
    assert served["finalOutput"]["chartType"] == "bar"
    assert schemaReads == [("p1", "orders", {})]
    [run] = sandboxRuns
    assert "requireHeadroom" not in run and "slotWaitSeconds" not in run
