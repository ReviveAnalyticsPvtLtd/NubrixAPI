"""Panel charts on decimal and timestamp columns come back as JSON, as the Panel now offers those columns (ISS-062)."""

import asyncio
import datetime
import json
from decimal import Decimal
from pathlib import Path

import pandas as pd
import pytest
from fastapi.responses import ORJSONResponse

from api.models import PanelChartDetails
from api.services.reportingService import ReportingService
from nubrix.utils import readYaml
from test.storageListingFixtures import FILE_URL, PROJECT_ID, fakeClient, largeFolder
from utils.codeExecutor import _remove_code_fences
from utils.initMethods import serializer

TABLE = pd.DataFrame({
    "plan": ["Basic", "Premium", "Basic"],
    "money": [Decimal("10.25"), Decimal("20.50"), Decimal("1.25")],
    "seen": pd.to_datetime(["2026-01-01", "2026-01-02", "2026-01-01"]),
    "seenUtc": pd.to_datetime(["2026-01-01", "2026-01-02", "2026-01-01"]).tz_localize("UTC"),
})


@pytest.fixture
def panel(monkeypatch):
    monkeypatch.setattr("api.services.reportingService.fetch_data", lambda projectId, tableName: TABLE.copy())
    monkeypatch.setattr("utils.initMethods.classify_table_size", lambda *_: {"size_class": "small"})
    monkeypatch.setattr("api.services.reportingService.updateProjectModifiedAt", lambda *_: None)
    monkeypatch.setenv("FILE_URL", FILE_URL)
    service = object.__new__(ReportingService)
    service.client = fakeClient(largeFolder({"services.parquet": {}}))
    service.codeTemplates = readYaml(str(Path(__file__).resolve().parents[1] / "codeTemplates.yaml"))

    def run(chartType, xAxis, yAxis, aggregationMetric="sum"):
        details = PanelChartDetails(projectId=PROJECT_ID, chartType=chartType, xAxis=xAxis, yAxis=yAxis,
                                    aggregationMetric=aggregationMetric, dataSource="services")
        response = asyncio.run(service.generatePanelChart(details))
        ORJSONResponse(content=response)  # what the route sends; raised on Decimal and Timestamp before
        return response

    return run


@pytest.mark.parametrize("chartType", ["bar", "pie", "line"])
def test_aDecimalColumnIsSummedAsNumbers(panel, chartType):
    data = panel(chartType, "plan", "money")["data"]

    assert data["labels"] == ["Basic", "Premium"]
    assert data["datasets"][0]["data"] == [11.5, 20.5]


def test_aDecimalCardIsANumber(panel):
    assert panel("card", "plan", "money")["data"] == 11.5


@pytest.mark.parametrize("column, first", [("seen", "2026-01-01T00:00:00"), ("seenUtc", "2026-01-01T00:00:00+00:00")])
def test_aTimestampXAxisHasIsoLabels(panel, column, first):
    data = panel("line", column, "money")["data"]

    assert data["labels"][0] == first
    assert data["datasets"][0]["data"] == [11.5, 20.5]


def test_theSavedWidgetCodeDrawsTheSameDecimalChart(panel, capsys):
    response = panel("bar", "plan", "money")
    capsys.readouterr()

    exec(_remove_code_fences(response["generatedCode"]), {"fetch_data": lambda projectId, tableName: TABLE.copy(), "serializer": serializer})

    assert json.loads(capsys.readouterr().out)["data"] == response["data"]


@pytest.mark.parametrize("metric, basic", [("sum", 11.5), ("mean", 5.75), ("median", 5.75), ("min", 1.25),
                                           ("max", 10.25), ("count", 2), ("std", pytest.approx(6.3639610307)), ("var", 40.5)])
def test_everyAggregationWorksOnADecimalColumnLiveAndSaved(panel, capsys, metric, basic):
    response = panel("bar", "plan", "money", metric)
    capsys.readouterr()
    exec(_remove_code_fences(response["generatedCode"]), {"fetch_data": lambda projectId, tableName: TABLE.copy(), "serializer": serializer})
    saved = json.loads(capsys.readouterr().out)

    # Premium has one row, so its std and var are empty; Basic is compared on both paths.
    assert response["data"]["datasets"][0]["data"][0] == basic
    assert saved["data"]["datasets"][0]["data"][0] == basic


def test_varianceOnADateColumnStillFails(panel):
    with pytest.raises(Exception):
        panel("bar", "plan", "seen", "var")


@pytest.mark.parametrize("value, expected", [
    (Decimal("12.50"), 12.5), (Decimal("-3"), -3.0), (Decimal("NaN"), None), (Decimal("Infinity"), None),
    (pd.Timestamp("2026-01-01 10:00"), "2026-01-01T10:00:00"), (datetime.date(2026, 1, 1), "2026-01-01"), (pd.NaT, None),
])
def test_theSerializerWritesDecimalsAsNumbers(value, expected):
    assert serializer(value) == expected
