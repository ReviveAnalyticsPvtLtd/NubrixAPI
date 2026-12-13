"""A Panel table chart on a large table shows the columns the user picked; the client sends no X or Y for it."""

import asyncio
import json
from pathlib import Path

import pandas as pd
import polars as pl
import pytest

from api.models import PanelChartDetails
from api.services.reportingService import ReportingService
from nubrix.utils import readYaml
from test.storageListingFixtures import FILE_URL, PROJECT_ID, fakeClient, largeFolder
from utils.codeExecutor import _remove_code_fences
from utils.initMethods import serializer

TABLE = pd.DataFrame({"plan": ["Basic", "Premium", "Basic"], "whole": [1, 2, 3], "other": [10, 20, 30]})


@pytest.fixture
def panel(monkeypatch):
    size = {"size_class": "large"}
    monkeypatch.setattr("api.services.reportingService.fetch_data", lambda projectId, tableName: TABLE.copy())
    monkeypatch.setattr("api.services.reportingService.scan_data", lambda projectId, tableName: pl.from_pandas(TABLE).lazy())
    monkeypatch.setattr("utils.initMethods.classify_table_size", lambda *_: size)
    monkeypatch.setattr("api.services.reportingService.updateProjectModifiedAt", lambda *_: None)
    monkeypatch.setenv("FILE_URL", FILE_URL)
    service = object.__new__(ReportingService)
    service.client = fakeClient(largeFolder({"services.parquet": {}}))
    service.codeTemplates = readYaml(str(Path(__file__).resolve().parents[1] / "codeTemplates.yaml"))

    def run(selectedColumns, sizeClass="large"):
        size["size_class"] = sizeClass
        details = PanelChartDetails(projectId=PROJECT_ID, chartType="table", dataSource="services", selectedColumns=selectedColumns)
        return asyncio.run(service.generatePanelChart(details))

    return run


def test_aLargeTableShowsEverySelectedColumn(panel):
    response = panel(["plan", "whole", "other"])

    assert response["columns"] == ["plan", "whole", "other"]
    assert response["data"][0] == {"plan": "Basic", "whole": 1, "other": 10}
    assert len(response["data"]) == 3


def test_aLargeTableWithNoSelectionShowsEveryColumn(panel):
    response = panel(None)

    assert response["columns"] == ["plan", "whole", "other"]
    assert response["data"][2] == {"plan": "Basic", "whole": 3, "other": 30}


def test_aLargeTableStopsAtTheRowLimit(panel, monkeypatch):
    monkeypatch.setattr("api.services.reportingService.PANEL_TABLE_ROW_LIMIT", 2)

    response = panel(["plan", "whole"])

    assert response["data"] == [{"plan": "Basic", "whole": 1}, {"plan": "Premium", "whole": 2}]


def test_theRowLimitIsTheSmallTableBoundary():
    from utils.initMethods import _classify_rows
    from api.services.reportingService import PANEL_TABLE_ROW_LIMIT

    assert _classify_rows(PANEL_TABLE_ROW_LIMIT - 1) == "medium" and _classify_rows(PANEL_TABLE_ROW_LIMIT) == "large"


@pytest.mark.parametrize("selectedColumns", [["other", "plan"], None, []])
def test_aLargeTableMatchesTheSmallTableAndTheSavedWidget(panel, capsys, selectedColumns):
    large = panel(selectedColumns)
    small = panel(selectedColumns, sizeClass="small")
    capsys.readouterr()

    exec(_remove_code_fences(large["generatedCode"]), {"fetch_data": lambda projectId, tableName: TABLE.copy(), "serializer": serializer})
    saved = json.loads(capsys.readouterr().out)

    assert (large["columns"], large["data"]) == (small["columns"], small["data"]) == (saved["columns"], saved["data"])
