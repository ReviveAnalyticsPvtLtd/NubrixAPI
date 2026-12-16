"""dashboardInsights.json writers take turns on the project's lock (ISS-045)."""

import copy
import json
import threading
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from utils import dashboardLock


def _record(pageId, id, status="new"):
    return {"id": id, "pageId": pageId, "status": status, "cacheKey": "old",
            "insights": {"diagnostic_insights": [], "prescriptive_actions": [], "missing_data": []}}


class _Storage:
    """dashboardInsights.json as storage holds it. `duringUpload` runs inside the next upload, before it lands."""

    def __init__(self, records):
        self.records = records
        self.duringUpload = None
        self.readFailure = None

    def from_(self, _bucket):
        return self

    def list(self, path=None, options=None):
        return [{"name": "dashboardInsights.json"}]

    def read(self, _projectId, _fileName):
        failure, self.readFailure = self.readFailure, None
        if failure:
            raise failure
        return copy.deepcopy(self.records)

    def upload(self, path, file, file_options=None):
        hook, self.duringUpload = self.duringUpload, None
        if hook:
            hook()
        self.records = json.loads(file)


@pytest.fixture
def storage():
    stored = _Storage([_record("page_2", "other-page"), _record("page_3", "kept")])
    with patch("api.services.utilityService.readJson", side_effect=stored.read):
        yield stored


def _service(storage, model=None):
    from api.services.utilityService import UtilityService
    service = UtilityService.__new__(UtilityService)
    service.client = SimpleNamespace(storage=storage)
    service.insightContextBuilder = SimpleNamespace(buildContext=lambda projectId, pageId: {"chartData": []})
    service.signalEngine = SimpleNamespace(buildStatisticalSummary=lambda chartData: {})
    service.payloadBuilder = SimpleNamespace(build=lambda context: "payload")
    service.imageToInsightsModule = model
    return service


def _alongsideTheNextUpload(storage, call):
    """Start `call` in another request while the next upload is in flight; go on once it waits on the lock or ends."""
    other = threading.Thread(target=call, daemon=True)

    def startOther():
        other.start()
        for _ in range(500):
            if dashboardLock._client.waiting or not other.is_alive():
                return
            threading.Event().wait(0.01)

    storage.duringUpload = startOther
    return other


def test_twoPageSavesAtOnceKeepBoth(storage):
    service = _service(storage)
    other = _alongsideTheNextUpload(storage, lambda: service._persistDashboardInsight("project_1", "page_4", {}, "k4"))

    service._persistDashboardInsight("project_1", "page_1", {}, "k1")
    other.join(30)

    assert sorted(record["pageId"] for record in storage.records) == ["page_1", "page_2", "page_3", "page_4"]


def test_statusUpdateDuringAPageSaveIsKept(storage):
    service = _service(storage)
    other = _alongsideTheNextUpload(storage, lambda: service.updateDashboardInsightStatus("project_1", "kept", "accepted"))

    service._persistDashboardInsight("project_1", "page_1", {}, "k1")
    other.join(30)

    assert {record["id"]: record["status"] for record in storage.records}["kept"] == "accepted"
    assert "page_1" in [record["pageId"] for record in storage.records]
