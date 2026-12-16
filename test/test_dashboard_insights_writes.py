"""dashboardInsights.json writers take turns on the project's lock, and a page insight is charged only once it is saved
(ISS-045)."""

import copy
import json
import threading
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from test.test_manual_billing_runtime import NOW, USER, database, read_row  # noqa: F401  (database: fixture)
from test.test_manual_checkout_http import checkout_database  # noqa: F401  (fixture)
from test.test_manual_payment_entrypoints import paid_then_request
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


class _Model:
    """Reports 1000 tokens through the callbacks, as a real model call does, then returns insights."""

    def __init__(self, storage, failReadAfterwards=False):
        self.storage = storage
        self.failReadAfterwards = failReadAfterwards

    def getInsights(self, payloadText, context=None, callbacks=None):
        usage = SimpleNamespace(message=SimpleNamespace(usage_metadata={"total_tokens": 1000}))
        for callback in callbacks or []:
            callback.on_llm_end(SimpleNamespace(generations=[[usage]]), run_id="model-run")
        if self.failReadAfterwards:
            self.storage.readFailure = ConnectionError("storage unavailable")
        return {"diagnostic_insights": ["fresh"], "prescriptive_actions": [], "missing_data": []}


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


@pytest.fixture
def paidUser(checkout_database, monkeypatch):
    repository, path = checkout_database
    paid_then_request(checkout_database, "monthly_prepaid", "topup")
    monkeypatch.setattr("api.services.billing.manualBillingRepository.getManualBillingRepository", lambda: repository)
    with patch("api.services.credits.manualCreditRepository.datetime", wraps=datetime) as clock:
        clock.now.return_value = NOW
        yield lambda: read_row(path, "credit_balances")["remaining_tokens"]


def _generate(service):
    from api.models import ImageToInsightsModel
    return service.getInsightsFromImage(ImageToInsightsModel(projectId="project_1", pageId="page_1", refresh=True), USER)


def test_aReadFailingAfterTheModelRanChargesNothing(storage, paidUser):
    before = paidUser()
    service = _service(storage, _Model(storage, failReadAfterwards=True))

    with pytest.raises(Exception, match="storage unavailable"):
        _generate(service)

    assert paidUser() == before
    assert "page_1" not in [record["pageId"] for record in storage.records]


def test_aSavedInsightIsChargedOnce(storage, paidUser):
    before = paidUser()

    assert _generate(_service(storage, _Model(storage)))["source"] == "generated"

    assert paidUser() == before - 1000


def test_aSaveThatCannotGetTheLockAnswersBusyAndChargesNothing(storage, paidUser, monkeypatch):
    from utils.dashboardLock import DashboardBusyError
    before = paidUser()
    monkeypatch.setattr(dashboardLock, "WAIT_SECONDS", 0.1)
    held = dashboardLock.dashboardInsightsLock("project_1")
    held.__enter__()
    try:
        with pytest.raises(DashboardBusyError) as caught:
            _generate(_service(storage, _Model(storage)))
        with pytest.raises(DashboardBusyError):
            _service(storage).updateDashboardInsightStatus("project_1", "kept", "accepted")
    finally:
        held.__exit__()

    assert caught.value.statusCode == 503
    assert paidUser() == before
