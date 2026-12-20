"""What a screen shows for a card's number (21.37M) and a map label's number (852,725); the saved widget keeps its own."""

import copy

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.routers import dashboard, reporting
from nubrix.components.cardText import formatCardValue, isCardText, withShownText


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

    assert withShownText(card) == {**card, "data": shown}


@pytest.mark.parametrize("text, percent", [("26.5%", True), ("4,512%", True), ("21.37M", False), ("26.5", False)])
def test_cardTextWithAPercentSignIsCardText(text, percent):
    assert isCardText(text) is not percent
    assert isCardText(text, percentLabel=True) is percent


def mapOf(label):
    point = {"id": "1", "lat": 34.04219327303753, "long": -118.2995963003412, "label": label}
    return {"chartType": "geoMap", "title": "m", "map": {"mapType": "scatterMap", "data": {"points": [point]}}}


@pytest.mark.parametrize("label, shown", [
    ("Los Angeles: 852725.0 revenue", "Los Angeles: 852,725 revenue"), ("SP: 5202955.05", "SP: 5,202,955.05"),
    ("SP: 5202955.0, 41746.0 orders", "SP: 5,202,955, 41,746 orders"), ("San Ysidro: 20.0% churn", "San Ysidro: 20% churn"),
    ("Margin: -1500.50", "Margin: -1,500.50"), ("Total $852725.0.", "Total $852,725."),
])
def test_aMapLabelShowsItsMeasuredNumbersWithSeparatorsAndNoPointZero(label, shown):
    assert withShownText(mapOf(label)) == mapOf(shown)


@pytest.mark.parametrize("label", [
    "Zip Code 90201: 105285", "SP: 41746 customers", "34.04219327303753, -118.2995963003412", "Fallbrook: 60.5% churn",
    "Revenue: 1,093,518.25", "v1.2.3", "2018.05.01", "10.0.0.1", "Costa Mesa: 0004-TLHLJ", "5202955.0e3", "12.0kg", "São Paulo", "",
])
def test_aMapLabelKeepsWholeNumbersCoordinatesAndCodes(label):
    assert withShownText(mapOf(label)) == mapOf(label)


@pytest.mark.parametrize("broken", [
    {}, {"map": None}, {"map": {}}, {"map": {"data": None}}, {"map": {"data": {"points": None}}},
    {"map": {"data": {"points": [None, "x", {}, {"label": None}, {"label": 5202955.0}]}}},
])
def test_aMapWithoutLabelTextIsUnchanged(broken):
    chart = {"chartType": "geoMap", **broken}

    assert withShownText(chart) == chart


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


def test_everyRouteThatSendsAChartShowsMapLabelsAndLeavesTheSavedLabelAlone(reportingClient, dashboardClient, monkeypatch):
    raw, shown = mapOf("Los Angeles: 852725.0 revenue"), mapOf("Los Angeles: 852,725 revenue")
    page = {"widgets": [raw]}

    async def chart(**_):
        return {"finalOutput": raw}

    async def panel(**_):
        return raw

    async def batch(**_):
        return page

    monkeypatch.setattr(reporting.reportingService, "generateChart", chart)
    monkeypatch.setattr(reporting.reportingService, "generatePanelChart", panel)
    monkeypatch.setattr(reporting.reportingService, "generateChartsInParallel", batch)
    monkeypatch.setattr(dashboard.dashboardService, "getData", lambda details: page)
    monkeypatch.setattr(dashboard.dashboardService, "editWidgetPosition", lambda details: page)

    answers = [
        reportingClient.post("/generateChart", json={"projectId": "p1", "inputQuery": "q"}).json()["finalOutput"],
        reportingClient.post("/generatePanelChart", json={"projectId": "p1", "chartType": "geoMap", "dataSource": "t"}).json(),
        reportingClient.post("/generateAndExportChartsInParallel",
                             json={"projectId": "p1", "inputQueries": ["q"]}).json()["pageData"]["widgets"][0],
        dashboardClient.post("/getData", json={"projectId": "p1", "page": "pg", "filters": None}).json()["pageData"]["widgets"][0],
        dashboardClient.put("/editWidgetPosition",
                            json={"projectId": "p1", "pageId": "pg", "pageName": "n", "widgets": []}).json()["pageData"]["widgets"][0],
    ]

    assert answers == [shown] * 5
    assert raw == mapOf("Los Angeles: 852725.0 revenue")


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
