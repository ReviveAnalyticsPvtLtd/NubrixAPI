"""A chart that fails in a KPI batch says why on its card, in one line the card can show, with no internal text (ISS-044)."""

import asyncio
import copy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from api.models import GenerateChartsInParallel
from nubrix.workflows.sqlChartWorkflow import _UNEXPECTED_MESSAGE
from utils.exceptionHandler import CustomException
from utils.sandboxSlots import BUSY_CODE, BUSY_MESSAGE, SandboxBusyError

BUSY = "The system was busy. Please try again."
UNEXPECTED = "Something went wrong. Please try again."
NOT_BUILT = "Couldn't build this from your data."
# The client cuts a card's line at about this many characters on its narrowest desktop width, with no hover text.
CARD_LINE = 40

SQL_ERROR = 'Binder Error: Table "salaries" does not have a column named "zebra"\nLINE 2: SELECT zebra FROM salaries'
TRACEBACK_ERROR = r"Error in [C:\app\nubrix\secret.py] at line [42]: password=hunter2"
INTERNALS = ("Binder", "salaries", "zebra", "SELECT", "secret.py", "line [", "hunter2", "Error in", "RuntimeError")


def _good(query):
    return {"finalOutput": {"chartType": "bar", "title": query, "data": {"labels": ["a"], "datasets": [{"data": [1]}]}}, "generatedCode": "code"}


@pytest.fixture
def batch(monkeypatch):
    """Run a real batch over `outcomes` (query -> what its workflow returns or raises). Returns (response, saved files)."""
    from api.services import reportingService as rs
    files = {
        "dashboardConfig.json": {"pg": {"name": "Page", "isAutomatic": True, "widgets": []}},
        "insights.json": {"insights": []},
    }

    class Bucket:
        def list(self, path=None, options=None):
            return [{"name": name} for name in files]

        def upload(self, path, file, file_options=None):
            files[path.split("/", 1)[1]] = json.loads(file)

    async def fetchJson(name):
        return copy.deepcopy(files[name])

    service = object.__new__(rs.ReportingService)
    service._getProjectMetadata = AsyncMock(return_value={"salaries": {}})
    service._projectMetadataUrl = lambda projectId, name="metadata.json": name
    service._fetchJson = fetchJson
    service.client = SimpleNamespace(storage=SimpleNamespace(from_=lambda bucket: Bucket()))

    def run(outcomes):
        def invoke(inputs, config=None):
            outcome = outcomes[inputs["inputQuery"]]
            if isinstance(outcome, Exception):
                raise outcome
            return copy.deepcopy(outcome)

        monkeypatch.setattr(rs, "_threadSqlParallelWorkflow", lambda: SimpleNamespace(invoke=invoke))
        page = asyncio.run(service.generateChartsInParallel(GenerateChartsInParallel(projectId="p1", inputQueries=list(outcomes))))
        return page, files

    monkeypatch.setattr(rs, "initParallelWorkflow", lambda mode: None)
    monkeypatch.setattr(rs, "_sqlConfig", lambda *args, **kwargs: {})
    monkeypatch.setattr(rs, "chartEngineMode", lambda: "on")
    monkeypatch.setattr(rs, "updateProjectModifiedAt", lambda *_: None)
    return run


def _byQuery(page):
    return {widget["query"]: widget for widget in page["widgets"]}


def test_aBusyChartSaysSoAndTheGoodChartsAreSaved(batch):
    page, files = batch({"first": _good("first"), "busy": {"finalOutput": {"error": BUSY_MESSAGE}}, "last": _good("last")})

    saved = _byQuery(files["dashboardConfig.json"]["pg"])
    assert saved == _byQuery(page)
    assert saved["busy"]["chartType"] == "card" and saved["busy"]["title"] == "Chart: busy"
    assert saved["busy"]["label"] == BUSY
    for query in ("first", "last"):
        assert saved[query]["chartType"] == "bar" and saved[query]["data"] == _good(query)["finalOutput"]["data"]


@pytest.mark.parametrize("outcome, reason", [
    ({"finalOutput": {"error": BUSY_MESSAGE}}, BUSY),
    (SandboxBusyError(), BUSY),
    (CustomException(RuntimeError("full"), statusCode=503, uiMessage=BUSY_MESSAGE, errorCode=BUSY_CODE), BUSY),
    ({"finalOutput": {"error": _UNEXPECTED_MESSAGE}}, UNEXPECTED),
    (RuntimeError(TRACEBACK_ERROR), UNEXPECTED),
    ({"finalOutput": {"error": SQL_ERROR}, "generatedCode": "SELECT zebra"}, NOT_BUILT),
])
def test_everyFailureShowsItsReasonAndNoInternals(batch, outcome, reason):
    page, files = batch({"good": _good("good"), "kpi": outcome})

    card = _byQuery(files["dashboardConfig.json"]["pg"])["kpi"]
    assert card["label"] == reason
    assert len(reason) <= CARD_LINE
    for text in (json.dumps(page), json.dumps(files)):
        assert not [internal for internal in INTERNALS if internal in text]


def test_whenEveryChartFailsEachCardHasItsOwnReason(batch):
    page, files = batch({
        "a": {"finalOutput": {"error": BUSY_MESSAGE}}, "b": RuntimeError(TRACEBACK_ERROR), "c": {"finalOutput": {"error": SQL_ERROR}},
    })

    assert [(w["query"], w["label"]) for w in page["widgets"]] == [("a", BUSY), ("b", UNEXPECTED), ("c", NOT_BUILT)]
    assert files["dashboardConfig.json"]["pg"]["widgets"] == page["widgets"]


def test_aRefreshStillLeavesTheFailureCardAlone(batch):
    from api.services.dashboardService import DashboardService
    page, _ = batch({"kpi": {"finalOutput": {"error": BUSY_MESSAGE}}})

    assert DashboardService._isRerunnable(page["widgets"][0]) is False
