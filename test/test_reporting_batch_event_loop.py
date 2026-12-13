"""The KPI chart batch waits for its charts without blocking the event loop, so the worker keeps serving other requests."""

import asyncio
import copy
import json
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

from api.models import GenerateChartsInParallel


class _Bucket:
    def __init__(self, files):
        self.files = files

    def list(self, path=None, options=None):
        return [{"name": name} for name in self.files]

    def upload(self, path, file, file_options=None):
        self.files[path.split("/", 1)[1]] = json.loads(file)


def _batch(monkeypatch, chartFor):
    from api.services import reportingService as rs
    files = {"dashboardConfig.json": {"pg": {"name": "Page", "isAutomatic": True, "widgets": []}},
             "insights.json": {"insights": []}}
    service = object.__new__(rs.ReportingService)
    service._getProjectMetadata = AsyncMock(return_value={})
    service._projectMetadataUrl = lambda projectId, name="metadata.json": name

    async def fetchJson(name):
        return copy.deepcopy(files[name])

    service._fetchJson = fetchJson
    service.client = SimpleNamespace(storage=SimpleNamespace(from_=lambda bucket: _Bucket(files)))
    monkeypatch.setattr(rs.ReportingService, "_generateSingleChartForParallel", staticmethod(chartFor))
    monkeypatch.setattr(rs, "initParallelWorkflow", lambda mode: None)
    monkeypatch.setattr(rs, "chartEngineMode", lambda: "on")
    monkeypatch.setattr(rs, "updateProjectModifiedAt", lambda *_: None)
    return files, lambda queries: service.generateChartsInParallel(GenerateChartsInParallel(projectId="p1", inputQueries=queries))


def _card(query):
    return {"finalOutput": {"chartType": "card", "title": query, "label": query, "data": 1}, "generatedCode": "code"}


def test_otherCoroutinesRunWhileTheBatchChartsRun(monkeypatch):
    started, release, released = threading.Event(), threading.Event(), []

    def chartFor(metadata, projectId, query, userId=None, mode=None):
        started.set()
        released.append(release.wait(2))  # only a coroutine on the batch's loop sets it
        return _card(query)

    files, batch = _batch(monkeypatch, chartFor)

    async def scenario():
        running = asyncio.create_task(batch(["kpi"]))
        while not started.is_set():
            await asyncio.sleep(0.01)
        release.set()
        await running

    asyncio.run(scenario())

    assert released == [True], "the event loop was blocked while the batch's chart ran"
    assert [w["title"] for w in files["dashboardConfig.json"]["pg"]["widgets"]] == ["kpi"]


def test_widgetsKeepTheQueryOrderWhenChartsFinishOutOfOrder(monkeypatch):
    delays = {"a": 0.3, "b": 0.15, "c": 0}

    def chartFor(metadata, projectId, query, userId=None, mode=None):
        time.sleep(delays[query])
        return _card(query)

    files, batch = _batch(monkeypatch, chartFor)
    asyncio.run(batch(["a", "b", "a", "c"]))

    assert [w["title"] for w in files["dashboardConfig.json"]["pg"]["widgets"]] == ["a", "b", "c"]
