"""A card's number reaches the screen as short text (21.37M); the saved widget keeps the number."""

import copy

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.routers import dashboard, reporting
from nubrix.components.cardText import formatCardValue, isCardText, withCardText


@pytest.mark.parametrize("value, text", [
    (0, "0"), (512, "512"), (2024, "2,024"), (4512, "4,512"), (26.4315, "26.43"), (0.5, "0.5"), (0.005, "0.01"),
    (0.004, "0"), (-0.004, "0"), (9999.99, "9,999.99"), (9999.996, "10K"), (10_000, "10K"), (99_441, "99.44K"),
    (99_400, "99.4K"), (100_000, "100K"), (999_994, "999.99K"), (999_999, "1M"), (1_093_518.25, "1.09M"),
    (21_371_131.69, "21.37M"), (-1_500_000, "-1.5M"), (2_500_000_000, "2.5B"), (1e15, "1,000T"), (-12.5, "-12.5"),
])
def test_numbersAreShortenedToAtMostTwoDecimals(value, text):
    assert formatCardValue(value) == text


@pytest.mark.parametrize("value", [True, False, None, "2024", "Brazil", "", float("nan"), float("inf"),
                                   float("-inf"), [1], {"n": 1}, 10 ** 400])
def test_anythingButAFiniteNumberIsUnchanged(value):
    result = formatCardValue(value)
    assert result is value or (result != result and value != value)


@pytest.mark.parametrize("label, data, shown", [
    ("Churn rate (%)", 26.5, "26.5%"), ("Scrap Rate (%)", 0.2412, "0.24%"), ("Late orders ( % )", 8, "8%"),
    ("Share (in %)", -3.25, "-3.25%"), ("Churn rate (%)", "26.5", "26.5"), ("Churn rate (%)", None, None),
    ("Top 10 Percent Revenue Share", 41.2, "41.2"), ("Revenue (%) by region", 41.2, "41.2"), (None, 41.2, "41.2"),
])
def test_aCardWhoseLabelEndsInPercentShowsItsNumberWithAPercentSign(label, data, shown):
    card = {"chartType": "card", "title": "t", "label": label, "data": data}

    assert withCardText(card) == {**card, "data": shown}


@pytest.mark.parametrize("text, percent", [("26.5%", True), ("4,512%", True), ("21.37M", False), ("26.5", False)])
def test_cardTextWithAPercentSignIsCardText(text, percent):
    assert isCardText(text) is not percent
    assert isCardText(text, percentLabel=True) is percent


CARD = {"chartType": "card", "title": "Revenue", "label": "Total revenue", "data": 21_371_131.69}
BAR = {"chartType": "bar", "title": "b", "data": {"labels": ["a"], "datasets": [{"data": [21_371_131.69]}]}}


@pytest.fixture
def reportingClient(monkeypatch):
    app = FastAPI()
    app.include_router(reporting.router)
    user = lambda: type("User", (), {"userId": "u1"})()
    for route in reporting.router.routes:
        for dependency in route.dependant.dependencies:
            app.dependency_overrides[dependency.call] = user
    monkeypatch.setattr(reporting, "requireProjectOwner", lambda projectId, user: None)
    return TestClient(app)


@pytest.fixture
def dashboardClient(monkeypatch):
    app = FastAPI()
    app.include_router(dashboard.router)
    app.dependency_overrides[dashboard.requireProductAccess] = lambda: object()
    monkeypatch.setattr(dashboard, "requireProjectOwner", lambda projectId, user: None)
    return TestClient(app)


def test_generateChartShowsTheCardAsShortTextAndLeavesTheServiceResultAlone(reportingClient, monkeypatch):
    produced = {"finalOutput": copy.deepcopy(CARD), "generatedCode": "code"}

    async def generateChart(chartDetails, userId=None):
        return produced

    monkeypatch.setattr(reporting.reportingService, "generateChart", generateChart)

    response = reportingClient.post("/generateChart", json={"projectId": "p1", "inputQuery": "total revenue"})

    assert response.status_code == 200
    assert response.json() == {"finalOutput": {**CARD, "data": "21.37M"}, "generatedCode": "code"}
    assert produced["finalOutput"]["data"] == 21_371_131.69


def test_generateChartLeavesOtherChartsAndErrorsAlone(reportingClient, monkeypatch):
    for finalOutput in (BAR, {"error": "no table"}, None):
        async def generateChart(chartDetails, userId=None, finalOutput=finalOutput):
            return {"finalOutput": finalOutput}

        monkeypatch.setattr(reporting.reportingService, "generateChart", generateChart)

        response = reportingClient.post("/generateChart", json={"projectId": "p1", "inputQuery": "q"})

        assert response.json() == {"finalOutput": finalOutput}


def test_generateChartSendsOnlyWhatTheAppsRead(reportingClient, monkeypatch):
    sent = {"projectId": "p1", "inputQuery": "q", "generatedCode": "code", "finalOutput": BAR}
    internal = {
        "metadata": {"orders": {"columns": [{"name": "a"}], "sample_row": {"a": 1}}},
        "rephrasedQuery": {"rephrasedOutput": "r", "doubt": None},
        "codeOutput": "Binder Error: nope",
        "debugAttempts": 1,
    }

    async def generateChart(chartDetails, userId=None):
        return {**sent, **internal}

    monkeypatch.setattr(reporting.reportingService, "generateChart", generateChart)

    response = reportingClient.post("/generateChart", json={"projectId": "p1", "inputQuery": "q"})

    assert response.json() == sent


def test_panelCardIsShortText(reportingClient, monkeypatch):
    async def generatePanelChart(panelChartDetails):
        return {**CARD, "data": 99_441, "generatedCode": "code"}

    monkeypatch.setattr(reporting.reportingService, "generatePanelChart", generatePanelChart)

    response = reportingClient.post("/generatePanelChart", json={"projectId": "p1", "chartType": "card", "dataSource": "t"})

    assert response.json() == {**CARD, "data": "99.44K", "generatedCode": "code"}


def test_kpiBatchPageShowsCardsAsShortText(reportingClient, monkeypatch):
    page = {"name": "KPIs", "widgets": [copy.deepcopy(CARD), copy.deepcopy(BAR)]}

    async def generateChartsInParallel(details, userId=None):
        return page

    monkeypatch.setattr(reporting.reportingService, "generateChartsInParallel", generateChartsInParallel)

    response = reportingClient.post("/generateAndExportChartsInParallel", json={"projectId": "p1", "inputQueries": ["q"]})

    assert response.json()["pageData"] == {"name": "KPIs", "widgets": [{**CARD, "data": "21.37M"}, BAR]}
    assert page["widgets"][0]["data"] == 21_371_131.69


@pytest.mark.parametrize("filters", [None, [{"region": "north"}]])
def test_dashboardPageShowsCardsAsShortText(dashboardClient, monkeypatch, filters):
    page = {"id": "pg", "widgets": [copy.deepcopy(CARD), {**CARD, "data": "2024"}, copy.deepcopy(BAR)]}
    monkeypatch.setattr(dashboard.dashboardService, "getData", lambda details: page)

    response = dashboardClient.post("/getData", json={"projectId": "p1", "page": "pg", "filters": filters})

    assert response.json()["pageData"]["widgets"] == [{**CARD, "data": "21.37M"}, {**CARD, "data": "2024"}, BAR]
    assert page["widgets"][0]["data"] == 21_371_131.69


def test_movingAWidgetShowsCardsAsShortText(dashboardClient, monkeypatch):
    monkeypatch.setattr(dashboard.dashboardService, "editWidgetPosition",
                        lambda details: {"name": "n", "widgets": [copy.deepcopy(CARD)]})

    response = dashboardClient.put("/editWidgetPosition",
                                   json={"projectId": "p1", "pageId": "pg", "pageName": "n", "widgets": []})

    assert response.json()["pageData"]["widgets"] == [{**CARD, "data": "21.37M"}]


def test_kpiBatchSavesTheExactNumber(monkeypatch):
    """The batch saves a card's number as its query gave it (64.761692, the int 7043); only the screen rounds."""
    import asyncio
    import json
    from unittest.mock import AsyncMock, MagicMock

    from api.models import GenerateChartsInParallel
    from api.services import reportingService as rs

    values = {"average charge": 64.761692, "customers": 7043}

    def chartFor(metadata, projectId, query, userId=None, mode=None):
        return {"finalOutput": {"chartType": "card", "title": query, "label": query, "data": values[query]},
                "generatedCode": "code"}

    service = object.__new__(rs.ReportingService)
    service._getProjectMetadata = AsyncMock(return_value={})
    service._projectMetadataUrl = lambda projectId, name: name
    page = {"name": "KPIs", "isAutomatic": True, "widgets": []}
    service._fetchJson = AsyncMock(side_effect=lambda name: {"insights": []} if name == "insights.json" else {"pg": page})
    service.client = MagicMock()
    service.client.storage.from_.return_value.list.return_value = [{"name": "dashboardConfig.json"}]
    monkeypatch.setattr(rs.ReportingService, "_generateSingleChartForParallel", staticmethod(chartFor))
    monkeypatch.setattr(rs, "initParallelWorkflow", lambda mode: None)
    monkeypatch.setattr(rs, "chartEngineMode", lambda: "on")
    monkeypatch.setattr(rs, "updateProjectModifiedAt", lambda *_: None)

    asyncio.run(service.generateChartsInParallel(GenerateChartsInParallel(projectId="p1", inputQueries=list(values))))

    uploads = service.client.storage.from_.return_value.upload.call_args_list
    saved = json.loads(next(c.kwargs["file"] for c in uploads if c.kwargs["path"].endswith("dashboardConfig.json")))
    data = {w["title"]: w["data"] for w in saved["pg"]["widgets"]}
    assert data == values
    assert type(data["customers"]) is int
