"""A Panel chart on a large table groups like the same chart on a small table and the saved widget: no blank group, sorted labels."""

import asyncio
import json
from pathlib import Path

import orjson
import polars as pl
import pyarrow as pa
import pytest
from fastapi.responses import ORJSONResponse

from api.models import PanelChartDetails
from api.services.reportingService import ReportingService
from nubrix.utils import readYaml
from test.storageListingFixtures import FILE_URL, PROJECT_ID, fakeClient, largeFolder
from utils.codeExecutor import _remove_code_fences
from utils.initMethods import serializer

# Both read paths start from the same cached Arrow table, as fetch_data and scan_data do.
TABLE = pa.table({
    "plan": ["Premium", None, "Basic", "Basic", "Zed", "Premium", None, "apple"],
    "whole": [3, 7, 5, None, None, None, 1, 2],
    "price": [1.5, 2.0, float("nan"), 4.0, None, 2.5, 1.0, 3.0],
    # A categorical column: pandas groups it in category order and keeps the unused category.
    "tier": pa.DictionaryArray.from_arrays(pa.array([0, 1, None, 0, 1, 0, None, 1], pa.int32()), pa.array(["gold", "bronze", "unused"])),
})
METRICS = ["sum", "mean", "median", "max", "min", "count", "std", "var"]


def plain(value):
    """What the route's ORJSONResponse sends: NaN becomes null."""
    return orjson.loads(ORJSONResponse(content=value).body)


@pytest.fixture
def panel(monkeypatch):
    size = {"size_class": "large"}
    def fetchData(projectId, tableName):
        assert size["size_class"] == "small", "a large table must take the lazy path"
        return TABLE.to_pandas()

    monkeypatch.setattr("api.services.reportingService.fetch_data", fetchData)
    monkeypatch.setattr("api.services.reportingService.scan_data", lambda projectId, tableName: pl.from_arrow(TABLE).lazy())
    monkeypatch.setattr("utils.initMethods.classify_table_size", lambda *_: size)
    monkeypatch.setattr("api.services.reportingService.updateProjectModifiedAt", lambda *_: None)
    monkeypatch.setenv("FILE_URL", FILE_URL)
    service = object.__new__(ReportingService)
    service.client = fakeClient(largeFolder({"services.parquet": {}}))
    service.codeTemplates = readYaml(str(Path(__file__).resolve().parents[1] / "codeTemplates.yaml"))

    def run(chartType, yAxis, aggregationMetric, sizeClass="large", xAxis="plan"):
        size["size_class"] = sizeClass
        details = PanelChartDetails(projectId=PROJECT_ID, chartType=chartType, xAxis=xAxis, yAxis=yAxis,
                                    aggregationMetric=aggregationMetric, dataSource="services")
        return asyncio.run(service.generatePanelChart(details))

    return run


def test_aLargeTableHasNoBlankGroupAndSortedLabels(panel):
    data = plain(panel("bar", "whole", "sum")["data"])

    assert data["labels"] == ["Basic", "Premium", "Zed", "apple"]
    assert data["datasets"][0]["data"] == [5, 3, 0, 2]


def test_aNaNPriceIsMissingOnALargeTable(panel):
    data = plain(panel("bar", "price", "count")["data"])

    assert data["datasets"][0]["data"] == [1, 2, 0, 1]


@pytest.mark.parametrize("yAxis", ["whole", "price"])
@pytest.mark.parametrize("metric", METRICS)
def test_aLargeTableMatchesTheSmallTableAndTheSavedWidget(panel, capsys, yAxis, metric):
    large = panel("bar", yAxis, metric)
    small = panel("bar", yAxis, metric, sizeClass="small")
    capsys.readouterr()

    exec(_remove_code_fences(large["generatedCode"]), {"fetch_data": lambda projectId, tableName: TABLE.to_pandas(), "serializer": serializer})
    saved = json.loads(capsys.readouterr().out)

    assert plain(large["data"]) == plain(small["data"]) == plain(saved["data"])


@pytest.mark.parametrize("chartType", ["line", "pie", "doughnut", "radar", "polarArea", "card"])
def test_everyGroupedChartTypeMatchesTheSmallTable(panel, chartType):
    # Only Basic sums "whole" to 5, so a card that picked any other first group would fail.
    assert plain(panel(chartType, "whole", "sum")["data"]) == plain(panel(chartType, "whole", "sum", sizeClass="small")["data"])


def test_aGroupedScatterMatchesTheSmallTable(panel):
    # A scatter needs a number X-Axis, so it groups "price" by "whole" rather than by the text "plan".
    assert plain(panel("scatter", "price", "sum", xAxis="whole")["data"]) == plain(panel("scatter", "price", "sum", sizeClass="small", xAxis="whole")["data"])


@pytest.mark.parametrize("metric", METRICS)
def test_aCategoryXOnALargeTableKeepsCategoryOrderAndUnusedCategories(panel, monkeypatch, capsys, metric):
    monkeypatch.setattr("api.services.reportingService.fetch_data", lambda projectId, tableName: TABLE.to_pandas())
    large = panel("bar", "whole", metric, xAxis="tier")
    small = panel("bar", "whole", metric, sizeClass="small", xAxis="tier")
    capsys.readouterr()

    exec(_remove_code_fences(large["generatedCode"]), {"fetch_data": lambda projectId, tableName: TABLE.to_pandas(), "serializer": serializer})
    saved = json.loads(capsys.readouterr().out)

    assert large["data"]["labels"] == ["gold", "bronze", "unused"]
    assert plain(large["data"]) == plain(small["data"]) == plain(saved["data"])
