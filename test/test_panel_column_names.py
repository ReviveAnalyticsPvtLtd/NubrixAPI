"""A Panel chart on any column name the loaders accept draws, and its saved code keeps working (ISS-047)."""

import asyncio
import copy
import csv
import io
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import polars as pl
import pytest

from api.models import GetData, PanelChartDetails
from api.services.dataLoadService import DataLoadService
from api.services.reportingService import ReportingService
from nubrix.utils import readYaml
from test.storageListingFixtures import FILE_URL, fakeClient, largeFolder
from test.test_run_filters_in_sandbox import salesStorage  # noqa: F401  (the sandbox's private storage)
from test.test_sandbox_storage_reads import PROJECT
from utils.codeExecutor import _remove_code_fences
from utils.initMethods import serializer
from utils.storedTables import writeStoredTableToPath

ODD_NAMES = [
    'Sales "net"', "Owner's share", "north\\new", "ends with \\", "two\nlines", "{braces}", "}", " padded ", "売上 é",
    "None", "$yAxis", "Unit.Price", "*", "^Sales.*$", "```", '"""',
]
PLAIN_NAME = "region"


def loadedTable(tmp_path, name):
    """The stored table of a CSV whose header holds the name, written and read back as an upload is."""
    text = io.StringIO()
    csv.writer(text).writerows([
        [name, "plain", "lat", "long", "city"],
        [10, "a", 19.5, 72.5, "Pune"],
        [20, "b", 18.5, 73.5, "Rome"],
        [30, "a", 17.5, 74.5, "Pune"],
    ])
    frame = DataLoadService._sanitizeDfForParquet(DataLoadService._readCsvUpload(text.getvalue().encode("utf-8")))
    path = str(tmp_path / "stored.parquet")
    writeStoredTableToPath(frame, PROJECT, "sales", path)
    table = pl.read_parquet(path)
    assert table.columns[0] == name
    return table


@pytest.fixture
def panel(monkeypatch):
    """Draws a Panel chart through the service: `panel(tables, blends=..., size=..., **details)`."""
    monkeypatch.setattr("api.services.reportingService.updateProjectModifiedAt", lambda *_: None)
    monkeypatch.setenv("FILE_URL", FILE_URL)

    def draw(tables, blends=None, size="small", **details):
        monkeypatch.setattr("utils.initMethods.classify_table_size", lambda *_: {"size_class": size})
        monkeypatch.setattr("api.services.reportingService.fetch_data", lambda _, name: tables[name].to_pandas())
        monkeypatch.setattr("api.services.reportingService.scan_data", lambda _, name: tables[name].lazy())
        bucket = largeFolder({f"{name}.parquet": {} for name in tables} | ({"blendConfig.json": blends} if blends else {}))
        service = object.__new__(ReportingService)
        service.client = fakeClient(bucket)
        service.codeTemplates = readYaml(str(Path(__file__).resolve().parents[1] / "codeTemplates.yaml"))

        async def fetchJson(url):
            return json.loads(bucket.readUrl(url).read())

        service._fetchJson = fetchJson
        return asyncio.run(service.generatePanelChart(PanelChartDetails(**{"projectId": PROJECT, "dataSource": "sales", **details})))

    return draw


def savedChart(response, tables, capsys):
    """What the widget's saved code draws when it is run again."""
    capsys.readouterr()
    exec(_remove_code_fences(response["generatedCode"]), {"fetch_data": lambda _, name: tables[name].to_pandas(), "serializer": serializer})
    return json.loads(capsys.readouterr().out)


def mapPoints(chart):
    return [(point["lat"], point["long"], point["label"]) for point in chart["map"]["data"]["points"]]


@pytest.mark.parametrize("name", [PLAIN_NAME, *ODD_NAMES])
@pytest.mark.parametrize("size", ["small", "large"])
def test_aChartOnTheColumnDrawsAndItsSavedCodeDrawsTheSame(panel, capsys, tmp_path, name, size):
    tables = {"sales": loadedTable(tmp_path, name)}

    asY = panel(tables, size=size, chartType="bar", xAxis="plain", yAxis=name, aggregationMetric="sum")
    asX = panel(tables, size=size, chartType="line", xAxis=name, yAxis="lat")
    table = panel(tables, size=size, chartType="table", selectedColumns=[name, "plain"])
    pivot = panel(tables, size=size, chartType="pivot", index=["plain"], values=[name], aggregationMetric="sum")

    assert asY["data"] == {"labels": ["a", "b"], "datasets": [{"label": f"sum of {name}", "data": [40, 20]}]}
    assert asY["title"] == f"Bar Chart of plain vs {name}"
    assert asX["data"]["labels"] == [10, 20, 30] and asX["xLabels"] == name
    assert table["data"][0] == {name: 10, "plain": "a"}
    for response in (asY, asX, table, pivot):
        saved = savedChart(response, tables, capsys)
        assert saved == {key: value for key, value in response.items() if key != "generatedCode"}


@pytest.mark.parametrize("name", [PLAIN_NAME, *ODD_NAMES])
def test_aCoordinateMapOnTheColumnKeepsItsPoints(panel, capsys, tmp_path, name):
    tables = {"sales": loadedTable(tmp_path, name)}

    response = panel(tables, chartType="geoMap", xAxis=name, yAxis="long", mapType="scatter")

    assert mapPoints(response) == [(10, 72.5, "10, 72.5"), (20, 73.5, "20, 73.5"), (30, 74.5, "30, 74.5")]
    assert mapPoints(savedChart(response, tables, capsys)) == mapPoints(response)


@pytest.mark.parametrize("name", [PLAIN_NAME, *ODD_NAMES])
def test_aCityMapOnTheColumnKeepsItsPoints(panel, capsys, tmp_path, monkeypatch, name):
    places = {"Pune": SimpleNamespace(latitude=18.52, longitude=73.86), "Rome": SimpleNamespace(latitude=41.9, longitude=12.5)}
    monkeypatch.setattr("geopy.geocoders.Nominatim.geocode", lambda _self, place: places.get(place))
    monkeypatch.setattr("geopy.extra.rate_limiter.RateLimiter", lambda func, **_: func)
    tables = {"sales": loadedTable(tmp_path, name)[:, 1:].rename({"city": name})}

    response = panel(tables, chartType="geoMap", zipCodeColumn=name)

    assert mapPoints(response) == [(18.52, 73.86, "Pune"), (41.9, 12.5, "Rome"), (18.52, 73.86, "Pune")]
    assert mapPoints(savedChart(response, tables, capsys)) == mapPoints(response)


@pytest.mark.parametrize("zipCodeColumn", [None, ""])
def test_aMapWithNoCityColumnChosenLooksNothingUp(panel, capsys, tmp_path, monkeypatch, zipCodeColumn):
    monkeypatch.setattr("geopy.geocoders.Nominatim.geocode", lambda *_: pytest.fail("no city column was chosen"))
    tables = {"sales": loadedTable(tmp_path, "None")}

    response = panel(tables, chartType="geoMap", zipCodeColumn=zipCodeColumn)

    assert mapPoints(response) == mapPoints(savedChart(response, tables, capsys)) == []


@pytest.mark.parametrize("name", [PLAIN_NAME, *ODD_NAMES])
def test_aPanelFilterOnTheColumnNarrowsTheChartAndItsSavedCode(panel, capsys, tmp_path, name):
    tables = {"sales": loadedTable(tmp_path, name)}

    response = panel(tables, chartType="table", selectedColumns=[name], isFilterApplied=True, filters=[{f"sales.{name}": {"min": 20}}])

    assert response["data"] == savedChart(response, tables, capsys)["data"] == [{name: 20}, {name: 30}]


@pytest.mark.parametrize("name", [PLAIN_NAME, *ODD_NAMES])
def test_aBlendNamedAndJoinedOnTheTextDraws(panel, capsys, tmp_path, name):
    tables = {
        "orders": loadedTable(tmp_path, name),
        "owners": pl.DataFrame({name: [10, 20], "owner": ["x", "y"]}),
    }
    blends = {name: {"tables": ["orders", "owners"], "blendOn": [name], "joinTypes": ["inner"]}}

    response = panel(tables, blends=blends, chartType="bar", dataSource=name, xAxis="owner", yAxis=name, aggregationMetric="sum")
    filtered = panel(tables, blends=blends, chartType="table", dataSource=name, filters=[{f"{name}.{name}": {"min": 20}}], selectedColumns=[name])

    assert response["data"]["labels"] == ["x", "y"] and response["data"]["datasets"][0]["data"] == [10, 20]
    assert savedChart(response, tables, capsys)["data"] == response["data"]
    assert filtered["title"] == f"{name} Data"
    assert filtered["data"] == savedChart(filtered, tables, capsys)["data"] == [{name: 20}]


@pytest.mark.parametrize("name", [PLAIN_NAME, "None", 'a "b" \'c\' \\new {d}\né. '], ids=["plain", "none", "every-odd-character"])
def test_dashboardFilterAndRefreshRedrawSavedWidgetsInTheSandbox(panel, salesStorage, tmp_path, monkeypatch, name):  # noqa: F811
    """The saved chart, table and map run in real sandbox children, as a dashboard filter and a refresh run them."""
    from api.services import dashboardService as module

    table = loadedTable(tmp_path, name)
    salesStorage.put(PROJECT, "sales.parquet", (tmp_path / "stored.parquet").read_bytes())
    tables = {"sales": table}
    drawn = {
        "chart": panel(tables, chartType="bar", xAxis="plain", yAxis=name, aggregationMetric="sum"),
        "table": panel(tables, chartType="table", selectedColumns=[name, "plain"]),
        "map": panel(tables, chartType="geoMap", xAxis=name, yAxis="long"),
    }
    stale = {"data": [], "map": {}}
    store = {"pg": {"name": "n", "widgets": [{**response, **stale, "id": kind, "layout": {}} for kind, response in drawn.items()]}}
    monkeypatch.setattr(module, "readJson", lambda *_: copy.deepcopy(store))
    service = module.DashboardService.__new__(module.DashboardService)
    service.client = MagicMock()

    def widgets(**how):
        return {widget["id"]: widget for widget in service.getData(GetData(projectId=PROJECT, page="pg", **how))["widgets"]}

    refreshed = widgets(refresh=True)
    assert refreshed["chart"]["data"] == drawn["chart"]["data"]
    assert refreshed["table"]["data"] == drawn["table"]["data"]
    assert mapPoints(refreshed["map"]) == mapPoints(drawn["map"])

    filtered = widgets(filters=[{f"sales.{name}": {"min": 20}}])
    assert filtered["chart"]["data"]["datasets"][0]["data"] == [30, 20]
    assert filtered["table"]["data"] == [{name: 20, "plain": "b"}, {name: 30, "plain": "a"}]
    assert [point[:2] for point in mapPoints(filtered["map"])] == [(20, 73.5), (30, 74.5)]
