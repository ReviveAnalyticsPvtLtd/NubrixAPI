"""Every dashboardConfig.json writer waits for the project's lock, then changes the file as it is stored by then (ISS-013)."""

import asyncio
import copy
import json
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError, LockNotOwnedError

from api.models import (CopyWidget, CreatePage, DeleteDashboardElement, EditWidgetPosition, ExportToDashboard,
                        GenerateChartsInParallel, GetData)
from utils import dashboardLock
from utils.dashboardLock import DashboardBusyError, dashboardConfigLock
from utils.projectStorage import StorageObjectNotFound

PYTHON = "df = fetch_data('p1', 'orders')\nprint(1)"
SAVED_MEANWHILE = {"name": "Saved meanwhile", "widgets": []}


def _widget(widgetId, **extra):
    return {"id": widgetId, "chartType": "card", "title": "T", "label": "L", "data": "old",
            "layout": {"x": 0, "y": 0, "w": 4, "h": 6}, "generatedCode": PYTHON, **extra}


def _files():
    return {
        "dashboardConfig.json": {"pg": {"name": "Page", "isAutomatic": True, "widgets": [_widget("A"), _widget("B")]},
                                 "pg2": {"name": "Page 2", "widgets": []}},
        "metadata.json": {"orders": {}},
        "insights.json": {"insights": []},
    }


class _Bucket:
    def __init__(self, files):
        self.files = files

    def list(self, path=None, options=None):
        return [{"name": name} for name in self.files]

    def upload(self, path, file, file_options=None):
        self.files[path.split("/", 1)[1]] = json.loads(file)


def _read(files):
    def read(projectId, name):
        if name not in files:
            raise StorageObjectNotFound(name)
        return copy.deepcopy(files[name])
    return read


def _dashboardService(monkeypatch, files):
    from api.services import dashboardService as module
    monkeypatch.setattr(module, "readJson", _read(files))
    monkeypatch.setattr(module, "updateProjectModifiedAt", lambda *_: None)
    manager = MagicMock()
    manager.run.side_effect = lambda code, projectId=None, filters=None: json.dumps({"data": "new"})
    monkeypatch.setattr(module, "replManager", manager)
    service = module.DashboardService.__new__(module.DashboardService)
    service.client = SimpleNamespace(storage=SimpleNamespace(from_=lambda bucket: _Bucket(files)))
    return service


def _reportingBatch(monkeypatch, files):
    from api.services import reportingService as rs
    service = object.__new__(rs.ReportingService)
    service._getProjectMetadata = AsyncMock(return_value={})
    service._projectMetadataUrl = lambda projectId, name="metadata.json": name

    async def fetchJson(name):
        return copy.deepcopy(files[name])

    service._fetchJson = fetchJson
    service.client = SimpleNamespace(storage=SimpleNamespace(from_=lambda bucket: _Bucket(files)))

    def chartFor(metadata, projectId, query, userId=None, mode=None):
        return {"finalOutput": {"chartType": "card", "title": query, "label": query, "data": 1}, "generatedCode": "code"}

    monkeypatch.setattr(rs.ReportingService, "_generateSingleChartForParallel", staticmethod(chartFor))
    monkeypatch.setattr(rs, "initParallelWorkflow", lambda mode: None)
    monkeypatch.setattr(rs, "chartEngineMode", lambda: "on")
    monkeypatch.setattr(rs, "updateProjectModifiedAt", lambda *_: None)
    return lambda: asyncio.run(service.generateChartsInParallel(GenerateChartsInParallel(projectId="p1", inputQueries=["kpi"])))


def _ids(page):
    return [widget["id"] for widget in page["widgets"]]


WRITERS = {
    "createPage": (
        lambda s: s.createPage(CreatePage(projectId="p1", pageName="New")),
        lambda saved: any(page["name"] == "New" for page in saved.values())),
    "exportToDashboard": (
        lambda s: s.exportToDashboard(ExportToDashboard(projectId="p1", page="pg", chartType="bar", title="Exported",
                                                        data={"x": [1]}, layout={"x": 0, "y": 9, "w": 6, "h": 10},
                                                        generatedCode="code")),
        lambda saved: saved["pg"]["widgets"][-1]["title"] == "Exported"),
    "copyWidget": (
        lambda s: s.copyWidget(CopyWidget(projectId="p1", sourcePage="pg", widgetId="A", targetPage="pg2")),
        lambda saved: len(saved["pg2"]["widgets"]) == 1),
    "editWidgetPosition": (
        lambda s: s.editWidgetPosition(EditWidgetPosition(projectId="p1", pageId="pg", pageName="Page",
                                                          widgets=[{"id": "A", "layout": {"x": 5, "y": 5, "w": 4, "h": 6}}])),
        lambda saved: saved["pg"]["widgets"][0]["layout"]["x"] == 5),
    "deleteDashboardElement": (
        lambda s: s.deleteDashboardElement(DeleteDashboardElement(projectId="p1", deletionObject="widget", id="B")),
        lambda saved: _ids(saved["pg"]) == ["A"]),
    "getData refresh": (
        lambda s: s.getData(GetData(projectId="p1", page="pg", refresh=True)),
        lambda saved: [w["data"] for w in saved["pg"]["widgets"]] == ["new", "new"]),
}


def _waitsThenSavesOnTheNewest(files, write):
    errors = []

    def run():
        try:
            write()
        except BaseException as error:  # surfaced below, in the test's thread
            errors.append(error)

    with dashboardConfigLock("p1"):
        writer = threading.Thread(target=run)
        writer.start()
        deadline = time.monotonic() + 10
        while dashboardLock._client.waiting == 0 and writer.is_alive() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert writer.is_alive() and dashboardLock._client.waiting == 1, "the writer saved without waiting for the dashboard lock"
        files["dashboardConfig.json"]["other"] = copy.deepcopy(SAVED_MEANWHILE)
    writer.join(10)
    assert not writer.is_alive() and not errors, errors
    saved = files["dashboardConfig.json"]
    assert saved["other"] == SAVED_MEANWHILE, "the writer overwrote a save made while it waited"
    return saved


@pytest.mark.parametrize("name", WRITERS)
def test_dashboardWriterWaitsForTheLockAndKeepsTheOtherSave(monkeypatch, name):
    files = _files()
    write, changed = WRITERS[name]
    service = _dashboardService(monkeypatch, files)

    saved = _waitsThenSavesOnTheNewest(files, lambda: write(service))

    assert changed(saved)


def test_reportingBatchWaitsForTheLockAndKeepsTheOtherSave(monkeypatch):
    files = _files()

    saved = _waitsThenSavesOnTheNewest(files, _reportingBatch(monkeypatch, files))

    assert _ids(saved["pg"])[:2] == ["A", "B"] and len(saved["pg"]["widgets"]) == 3


def test_reportingBatchNamesANewPageWithTheLockFree(monkeypatch):
    """The page-naming model call has no timeout of its own, so it must never run while the batch holds the lock."""
    from api.services import reportingService as rs

    files = {"insights.json": {"insights": []}}
    namedWithLockFree = []

    class NameChain:
        def invoke(self, inputs, config=None):
            try:
                with dashboardConfigLock("p1"):
                    namedWithLockFree.append(True)
            except DashboardBusyError:
                namedWithLockFree.append(False)
            return " Sales KPIs "

    monkeypatch.setattr(dashboardLock, "WAIT_SECONDS", 0.1)
    monkeypatch.setattr(rs, "buildLlmChain", lambda *args, **kwargs: NameChain())
    monkeypatch.setattr("utils.llm.getLangfuseConfig", lambda **kwargs: {})

    page = _reportingBatch(monkeypatch, files)()

    assert namedWithLockFree == [True]
    assert page["name"] == "Sales KPIs" and page["isAutomatic"] is True
    saved = files["dashboardConfig.json"]
    assert [p["name"] for p in saved.values()] == ["Sales KPIs"] and len(next(iter(saved.values()))["widgets"]) == 1


def test_aWriterThatWaitsTooLongIsRefusedWith503(monkeypatch):
    monkeypatch.setattr(dashboardLock, "WAIT_SECONDS", 0.1)
    with dashboardConfigLock("p1"):
        with pytest.raises(DashboardBusyError) as refused:
            with dashboardConfigLock("p1"):
                pass
    assert refused.value.statusCode == 503


def test_unreachableRedisIsRefusedWith503(monkeypatch):
    lock = MagicMock()
    lock.acquire.side_effect = RedisConnectionError("down")
    monkeypatch.setattr(dashboardLock, "_client", SimpleNamespace(lock=lambda *a, **k: lock))
    with pytest.raises(DashboardBusyError) as refused:
        with dashboardConfigLock("p1"):
            pass
    assert refused.value.statusCode == 503


def test_aLockThatRanOutDoesNotFailTheFinishedWrite(monkeypatch):
    lock = MagicMock()
    lock.acquire.return_value = True
    lock.release.side_effect = LockNotOwnedError("expired")
    monkeypatch.setattr(dashboardLock, "_client", SimpleNamespace(lock=lambda *a, **k: lock))
    with dashboardConfigLock("p1"):
        pass


def test_otherProjectsDoNotWait(monkeypatch):
    monkeypatch.setattr(dashboardLock, "WAIT_SECONDS", 0.1)
    with dashboardConfigLock("p1"):
        with dashboardConfigLock("p2"):
            pass


def test_asyncWithTakesAndGivesBackTheLock():
    async def hold():
        async with dashboardConfigLock("p1"):
            pass

    asyncio.run(hold())
    with dashboardConfigLock("p1"):
        pass


def test_reportingBatchSavesAStackedChartStacked(monkeypatch):
    from api.services import reportingService as rs
    files = _files()
    batch = _reportingBatch(monkeypatch, files)
    chart = {"chartType": "bar", "title": "kpi", "xLabels": "X", "yLabels": "Y",
             "data": {"labels": [], "datasets": []}, "stacked": True}
    monkeypatch.setattr(rs.ReportingService, "_generateSingleChartForParallel",
                        staticmethod(lambda *args, **kwargs: {"finalOutput": chart, "generatedCode": "code"}))

    batch()

    assert files["dashboardConfig.json"]["pg"]["widgets"][-1]["stacked"] is True
