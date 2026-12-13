"""A Panel scatter is refused only when the client can draw none of its X values: it places each point at Number(x)."""

import asyncio
from decimal import Decimal
from pathlib import Path

import polars as pl
import pyarrow as pa
import pytest

from api.models import PanelChartDetails
from api.services.reportingService import ReportingService
from nubrix.utils import readYaml
from test.storageListingFixtures import FILE_URL, PROJECT_ID, fakeClient, largeFolder
from utils.exceptionHandler import CustomException

TABLE = pa.table({
    "contract": ["Month-to-Month", "One Year", "Two Year", "One Year"],
    "tenure": [1, 12, 24, 6],
    "charge": [29.85, 56.95, 53.85, 42.30],
    "refunds": [0.0, 12.5, 0.0, 3.25],
    "fee": pa.array([Decimal("1.50"), Decimal("2.25"), None, Decimal("0.75")], pa.decimal128(6, 2)),
    "paperless": [True, False, True, True],
    # Text holding numbers: Number("90001") draws, so these charts drew before and still do.
    "zip": ["90001", " 90002 ", None, "90003"],
    "note": ["12", "N/A", None, "7"],
    "signed": pa.array([1_700_000_000_000_000, 1_710_000_000_000_000, None, 1_720_000_000_000_000], pa.timestamp("us")),
    "blank": pa.array([None, None, None, None], pa.float64()),
})


@pytest.fixture
def panel(monkeypatch):
    monkeypatch.setattr("api.services.reportingService.fetch_data", lambda projectId, tableName: TABLE.to_pandas())
    monkeypatch.setattr("api.services.reportingService.scan_data", lambda projectId, tableName: pl.from_arrow(TABLE).lazy())
    size = {"size_class": "small"}
    monkeypatch.setattr("utils.initMethods.classify_table_size", lambda *_: size)
    monkeypatch.setattr("api.services.reportingService.updateProjectModifiedAt", lambda *_: None)
    monkeypatch.setenv("FILE_URL", FILE_URL)
    service = object.__new__(ReportingService)
    service.client = fakeClient(largeFolder({"services.parquet": {}}))
    service.codeTemplates = readYaml(str(Path(__file__).resolve().parents[1] / "codeTemplates.yaml"))

    def run(xAxis, sizeClass, chartType="scatter", aggregationMetric=None):
        size["size_class"] = sizeClass
        details = PanelChartDetails(projectId=PROJECT_ID, chartType=chartType, xAxis=xAxis, yAxis="charge",
                                    aggregationMetric=aggregationMetric, dataSource="services")
        return asyncio.run(service.generatePanelChart(details))

    return run


def drawn(value):
    """What the client's Number(x) makes of a point's x, with NaN as None."""
    if value is None or value != value:
        return None
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return float(value)


@pytest.mark.parametrize("sizeClass", ["small", "large"])
@pytest.mark.parametrize("aggregationMetric", [None, "mean"])
@pytest.mark.parametrize("xAxis", ["contract", "signed", "blank"])
def test_aScatterWhoseXCannotDrawIsRefusedInPlainWords(panel, xAxis, sizeClass, aggregationMetric):
    with pytest.raises(CustomException) as refused:
        panel(xAxis, sizeClass, aggregationMetric=aggregationMetric)

    assert refused.value.statusCode == 400
    assert refused.value.uiMessage == (
        f'A scatter chart needs numbers on the X-Axis, and "{xAxis}" has none. '
        "Pick a number column, or use a bar chart to compare its values."
    )


@pytest.mark.parametrize("sizeClass", ["small", "large"])
@pytest.mark.parametrize("xAxis", ["tenure", "refunds", "fee", "paperless", "zip", "note"])
def test_aScatterWhoseXDrawsKeepsEveryPoint(panel, xAxis, sizeClass):
    points = panel(xAxis, sizeClass)["data"]["datasets"][0]["data"]

    assert [drawn(point["x"]) for point in points] == [drawn(value) for value in TABLE[xAxis].to_pylist()]


@pytest.mark.parametrize("sizeClass", ["small", "large"])
@pytest.mark.parametrize("xAxis", ["tenure", "paperless", "zip"])
def test_anAggregatedScatterWhoseXDrawsIsAllowed(panel, xAxis, sizeClass):
    assert panel(xAxis, sizeClass, aggregationMetric="sum")["data"]["datasets"][0]["data"]


@pytest.mark.parametrize("sizeClass", ["small", "large"])
def test_aBarChartOnATextXIsStillAllowed(panel, sizeClass):
    assert panel("contract", sizeClass, chartType="bar", aggregationMetric="sum")["data"]["labels"] == ["Month-to-Month", "One Year", "Two Year"]


def test_aLargeTableRefusesBeforeReadingTheChartColumns(panel, monkeypatch):
    collected = []
    real = pl.LazyFrame.collect
    monkeypatch.setattr(pl.LazyFrame, "collect", lambda self, *a, **k: collected.append(self.collect_schema().names()) or real(self, *a, **k))

    with pytest.raises(CustomException):
        panel("signed", "large")

    assert collected == []
