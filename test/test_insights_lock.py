"""Every insights.json writer holds the project's KPI lock from its read to its upload, so overlapping saves keep
each other's changes (ISS-059)."""

import copy
import threading
import time
from types import SimpleNamespace

import pytest

from api.models import DeleteDashboardElement
from test.test_dashboard_config_lock import _Bucket, _dashboardService, _read, _reportingBatch, _widget
from utils import dashboardLock
from utils.dashboardLock import DashboardBusyError


def _files():
    return {
        "dashboardConfig.json": {"pg": {"name": "Page", "isAutomatic": True,
                                        "widgets": [_widget("A", query="old"), _widget("M", query="added meanwhile")]}},
        "metadata.json": {"orders": {}},
        "insights.json": {"insights": [{"id": 1, "query": "kpi", "isCharted": False},
                                       {"id": 2, "query": "old", "isCharted": True}]},
    }


def _managementService(monkeypatch, files, fresh, duringModelCall=lambda: None):
    from api.services import managementService as module
    monkeypatch.setattr(module, "readJson", _read(files))
    monkeypatch.setattr(module, "updateProjectModifiedAt", lambda *_: None)
    service = module.ManagementService.__new__(module.ManagementService)
    service.client = SimpleNamespace(storage=SimpleNamespace(from_=lambda bucket: _Bucket(files)))

    def generateRaw(projectId, userId=None):
        duringModelCall()
        return [{"query": query} for query in fresh]

    service._generateRawInsights = generateRaw
    return service


def _batchWithChartsThat(monkeypatch, files, overlap):
    """The batch for KPI "kpi"; `overlap` runs while its chart is being made, before any of its writes."""
    from api.services import reportingService as rs
    batch = _reportingBatch(monkeypatch, files)

    def chartFor(metadata, projectId, query, userId=None, mode=None):
        overlap()
        return {"finalOutput": {"chartType": "card", "title": query, "label": query, "data": 1}, "generatedCode": "code"}

    monkeypatch.setattr(rs.ReportingService, "_generateSingleChartForParallel", staticmethod(chartFor))
    return batch


def _kpis(files):
    return [(insight["query"], insight["isCharted"]) for insight in files["insights.json"]["insights"]]


@pytest.mark.parametrize("fresh, expected", [
    (["kpi", "fresh"], [("kpi", True), ("fresh", False)]),
    (["fresh"], [("fresh", False)]),
], ids=["kpi kept", "kpi dropped"])
def test_batchKeepsARegenerationThatLandedWhileItsChartsRan(monkeypatch, fresh, expected):
    files = _files()
    regeneration = _managementService(monkeypatch, files, fresh)

    _batchWithChartsThat(monkeypatch, files, lambda: regeneration.generateInsightsForProject("p1"))()

    assert _kpis(files) == expected


def test_batchKeepsADeleteReconciliationThatLandedWhileItsChartsRan(monkeypatch):
    files = _files()
    dashboard = _dashboardService(monkeypatch, files)
    deleteOld = lambda: dashboard.deleteDashboardElement(DeleteDashboardElement(projectId="p1", deletionObject="widget", id="A"))

    _batchWithChartsThat(monkeypatch, files, deleteOld)()

    assert _kpis(files) == [("kpi", True), ("old", False)]
    assert [w["id"] for w in files["dashboardConfig.json"]["pg"]["widgets"]][:1] == ["M"]


def _deleteOld(monkeypatch, files):
    dashboard = _dashboardService(monkeypatch, files)
    return lambda: dashboard.deleteDashboardElement(DeleteDashboardElement(projectId="p1", deletionObject="widget", id="A"))


WRITERS = {
    "batch": (
        lambda monkeypatch, files: _reportingBatch(monkeypatch, files),
        lambda kpis: ("kpi", True) in kpis and ("old", True) in kpis),
    "regeneration keeping charted KPIs": (
        lambda monkeypatch, files: lambda: _managementService(monkeypatch, files, ["fresh"]).generateInsightsForProject(
            "p1", preserveCharted=True),
        lambda kpis: ("old", True) in kpis and ("fresh", False) in kpis),
    "delete reconciliation": (
        _deleteOld,
        lambda kpis: ("kpi", False) in kpis and ("old", False) in kpis),
}


@pytest.mark.parametrize("name", WRITERS)
def test_insightsWriterWaitsForTheLockAndKeepsTheOtherSave(monkeypatch, name):
    from utils.dashboardLock import insightsLock
    files = _files()
    build, changed = WRITERS[name]
    write = build(monkeypatch, files)
    errors = []

    def run():
        try:
            write()
        except BaseException as error:  # surfaced below, in the test's thread
            errors.append(error)

    with insightsLock("p1"):
        writer = threading.Thread(target=run)
        writer.start()
        deadline = time.monotonic() + 10
        while dashboardLock._client.waiting == 0 and writer.is_alive() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert writer.is_alive() and dashboardLock._client.waiting == 1, "the writer saved without waiting for the KPI lock"
        files["insights.json"]["insights"].append({"id": 3, "query": "added meanwhile", "isCharted": True})
    writer.join(10)
    assert not writer.is_alive() and not errors, errors
    kpis = _kpis(files)
    assert ("added meanwhile", True) in kpis, "the writer overwrote a KPI save made while it waited"
    assert changed(kpis)


def test_plainRegenerationWaitsForTheLock(monkeypatch):
    from utils.dashboardLock import insightsLock
    monkeypatch.setattr(dashboardLock, "WAIT_SECONDS", 0.1)
    files = _files()
    with insightsLock("p1"):
        with pytest.raises(DashboardBusyError) as refused:
            _managementService(monkeypatch, files, ["fresh"]).generateInsightsForProject("p1")
    assert refused.value.statusCode == 503
    assert _kpis(files) == [("kpi", False), ("old", True)]


def test_regenerationCallsTheModelWithTheLockFree(monkeypatch):
    from utils.dashboardLock import insightsLock
    monkeypatch.setattr(dashboardLock, "WAIT_SECONDS", 0.1)
    files = _files()
    lockFree = []

    def probe():
        try:
            with insightsLock("p1"):
                lockFree.append(True)
        except DashboardBusyError:
            lockFree.append(False)

    _managementService(monkeypatch, files, ["fresh"], duringModelCall=probe).generateInsightsForProject("p1", preserveCharted=True)

    assert lockFree == [True]
    assert _kpis(files) == [("old", True), ("fresh", False)]


@pytest.mark.parametrize("name", ["batch", "delete reconciliation"])
def test_aBusyKpiLockRefusesWith503AndWritesNothing(monkeypatch, name):
    from utils.dashboardLock import insightsLock
    monkeypatch.setattr(dashboardLock, "WAIT_SECONDS", 0.1)
    files = _files()
    before = copy.deepcopy(files)
    write = WRITERS[name][0](monkeypatch, files)

    with insightsLock("p1"):
        with pytest.raises(DashboardBusyError) as refused:
            write()

    assert refused.value.statusCode == 503
    assert files == before


@pytest.mark.parametrize("name", ["batch", "delete reconciliation"])
def test_pathsHoldingBothLocksTakeTheDashboardLockFirst(monkeypatch, name):
    files = _files()
    write = WRITERS[name][0](monkeypatch, files)
    locks = dashboardLock._client
    makeLock, taken = locks.lock, []

    def recordingLock(lockName, **kwargs):
        lock = makeLock(lockName, **kwargs)
        acquire = lock.acquire

        def recordAcquire():
            taken.append(lockName.split(":")[0])
            return acquire()

        lock.acquire = recordAcquire
        return lock

    monkeypatch.setattr(locks, "lock", recordingLock)

    write()

    assert taken == ["dashboardConfig", "insights"]


class _UnreadableKpiList(dict):
    """Stored files whose KPI list exists but cannot be fetched."""

    def __getitem__(self, name):
        if name == "insights.json":
            raise RuntimeError("storage read failed")
        return super().__getitem__(name)


@pytest.mark.parametrize("stored", [True, False], ids=["list unreadable", "no list yet"])
def test_batchLeavesTheKpiListAloneWhenItCannotReadIt(monkeypatch, stored):
    """Before, a failed read made the batch upload an empty list over the stored one."""
    files = _files()
    if not stored:
        del files["insights.json"]
    before = copy.deepcopy(files.get("insights.json"))
    files = _UnreadableKpiList(files)

    page = _reportingBatch(monkeypatch, files)()

    assert len(page["widgets"]) == 3
    assert files.get("insights.json") == before
