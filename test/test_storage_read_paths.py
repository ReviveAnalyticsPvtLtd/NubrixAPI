"""Every service read of AnalyticsHub must work once the bucket is private.

FILE_URL points at the public route, so a read that still uses it gets the
private-bucket refusal. Several callers swallow read errors, so each test
asserts on what the read produced, not only that nothing raised.
"""

import asyncio
import io
import json
import re
import types
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import polars as pl
import pyarrow.parquet as pq
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from api.routers import blends, manager
from api.services import blendService as blendModule
from api.services import dashboardService as dashboardModule
from api.services import dataLoadService as dataLoadModule
from api.services import managementService as managementModule
from api.services import reportingService as reportingModule
from api.services import transformationService as transformationModule
from api.services import utilityService as utilityModule
from nubrix.components.insightContextBuilder import InsightContextBuilder
from nubrix.components import reportGenerator as reportGeneratorModule
from test.privateStorageFixtures import SERVICE_KEY, FakePrivateStorage, markedParquet
from utils import exceptionHandler, initMethods
from utils.exceptionHandler import CustomException

PROJECT = "11111111-2222-4333-8444-555555555555"
REPOSITORY = Path(__file__).resolve().parent.parent


class _EmptyQuery:
    """A Supabase table query that always returns the configured rows."""

    def __init__(self, rows=()):
        self.rows = list(rows)

    def __getattr__(self, _name):
        return lambda *_args, **_kwargs: self

    def execute(self):
        return types.SimpleNamespace(data=self.rows)


class _FakeClient:
    """Stands in for the Supabase client: lists from the fake bucket and records uploads."""

    def __init__(self, fake: FakePrivateStorage, rows=()):
        self.uploads: dict[str, dict | list] = {}
        self._fake = fake
        self._rows = rows
        self.storage = types.SimpleNamespace(from_=self._bucket)

    def table(self, _name):
        return _EmptyQuery(self._rows)

    def _bucket(self, bucketName):
        return types.SimpleNamespace(list=self._list if bucketName == "AnalyticsHub" else lambda *a, **k: [], upload=self._upload, remove=lambda *a, **k: None)

    def _list(self, path=None, options=None):
        prefix = f"AnalyticsHub/{path}/"
        return [
            {"name": key[len(prefix):], "metadata": {"lastModified": "2026-10-31T00:00:00.000Z"}}
            for key in self._fake.objects if key.startswith(prefix)
        ]

    def _upload(self, path, file, file_options=None):
        self.uploads[path.split("/")[-1]] = json.loads(file)


@pytest.fixture
def storage(monkeypatch):
    fake = FakePrivateStorage()
    monkeypatch.setenv("SUPABASE_URL", fake.url)
    monkeypatch.setenv("SUPABASE_KEY", SERVICE_KEY)
    monkeypatch.setenv("FILE_URL", fake.url + "/storage/v1/object/public/AnalyticsHub/{projectId}/{fileName}.parquet")
    yield fake
    fake.close()


@pytest.fixture
def client(storage, monkeypatch):
    fake = _FakeClient(storage)
    for service in (blendModule.blendService, dashboardModule.dashboardService, dataLoadModule.dataLoadService,
                    managementModule.managementService, utilityModule.utilityService):
        monkeypatch.setattr(service, "client", fake)
    monkeypatch.setattr(dashboardModule, "client", fake)
    for module in (blendModule, dashboardModule, dataLoadModule, managementModule):
        monkeypatch.setattr(module, "updateProjectModifiedAt", lambda *_args: None)
    return fake


def _parquet(frame: dict) -> bytes:
    buffer = io.BytesIO()
    pl.DataFrame(frame).write_parquet(buffer)
    return buffer.getvalue()


def _assertAuthenticated(storage, *fileNames):
    """Every read went to the authenticated route with the service key, and none to the public one."""
    reads = [r for r in storage.requests if r["method"] == "GET"]
    assert sorted({r["path"].rsplit("/", 1)[-1] for r in reads}) == sorted(fileNames)
    for read in reads:
        assert read["path"].startswith("/storage/v1/object/AnalyticsHub/")
        assert read["authorization"] == f"Bearer {SERVICE_KEY}"


# --- blendService ---------------------------------------------------------


def test_createDataBlendKeepsExistingBlends(storage, client):
    storage.putJson(PROJECT, "blendConfig.json", {"old": {"tables": ["a"]}})
    details = types.SimpleNamespace(projectId=PROJECT, tables=["a", "b"], blendOn=["id"], joinTypes=["inner"], blendName="new")

    blendModule.blendService.createDataBlend(details)

    assert set(client.uploads["blendConfig.json"]) == {"old", "new"}
    _assertAuthenticated(storage, "blendConfig.json")


def test_deleteDataBlendRemovesOnlyThatBlend(storage, client):
    storage.putJson(PROJECT, "blendConfig.json", {"keep": {"tables": ["a"]}, "drop": {"tables": ["b"]}})

    blendModule.blendService.deleteDataBlend(types.SimpleNamespace(projectId=PROJECT, blendName="drop"))

    assert client.uploads["blendConfig.json"] == {"keep": {"tables": ["a"]}}


@pytest.mark.parametrize("blends", [None, {"keep": {"tables": ["a"]}}])
def test_deleteDataBlendAnswers404ForAnUnknownBlend(storage, client, blends):
    if blends is not None:
        storage.putJson(PROJECT, "blendConfig.json", blends)

    with pytest.raises(CustomException) as failure:
        blendModule.blendService.deleteDataBlend(types.SimpleNamespace(projectId=PROJECT, blendName="drop"))

    assert failure.value.statusCode == 404
    assert client.uploads == {}


def test_getDataSourcesReadsBlendsAndMetadata(storage, client):
    storage.putJson(PROJECT, "blendConfig.json", {"b1": {"tables": ["a"], "joinTypes": [], "blendOn": []}})
    storage.putJson(PROJECT, "metadata.json", {"a": {"isActive": True}})

    sources = blendModule.blendService.getDataSources(PROJECT)

    assert sources["rawTables"] == ["a"] and sources["blendedTables"] == ["b1"]
    _assertAuthenticated(storage, "blendConfig.json", "metadata.json")


def test_getDataSourcesIsEmptyBeforeAnyTableIsLoaded(storage, client):
    assert blendModule.blendService.getDataSources(PROJECT) == {"blends": [], "rawTables": [], "blendedTables": []}


def test_getDataSourcesStillFailsWhenStorageRefusesTheRead(storage, client, monkeypatch):
    storage.putJson(PROJECT, "metadata.json", {"a": {"isActive": True}})
    monkeypatch.setenv("SUPABASE_KEY", "anon-key")

    with pytest.raises(CustomException) as failure:
        blendModule.blendService.getDataSources(PROJECT)

    assert failure.value.statusCode == 500


def test_getFieldsFromSourcesReadsABlend(storage, client):
    column = {"name": "id", "type": "int64"}
    storage.putJson(PROJECT, "metadata.json", {"a": {"columns": [column]}, "b": {"columns": [column]}})
    storage.putJson(PROJECT, "blendConfig.json", {"b1": {"tables": ["a", "b"], "blendOn": ["id"]}})

    fields = blendModule.blendService.getFieldsFromSources(types.SimpleNamespace(projectId=PROJECT, tableName="b1"))

    assert "id" in fields["numericalColumns"]
    _assertAuthenticated(storage, "blendConfig.json", "metadata.json")


@pytest.fixture
def fields(storage, client, monkeypatch):
    """POST /blends/getFieldsFromSources as the website calls it."""
    app = FastAPI()
    app.include_router(blends.router)
    app.dependency_overrides[blends.requireProductAccess] = lambda: object()
    monkeypatch.setattr(blends, "requireProjectOwner", lambda *_args: None)
    http = TestClient(app)
    return lambda tableName: http.post("/getFieldsFromSources", json={"projectId": PROJECT, "tableName": tableName})


def _assertTableNotFound(answer, tableName):
    assert answer.status_code == 404, answer.text
    assert answer.json()["detail"]["message"] == f"Table '{tableName}' not found."


def test_getFieldsFromSourcesBeforeAnyTableIsLoadedIsNotFound(fields):
    _assertTableNotFound(fields("sales"), "sales")


@pytest.mark.parametrize("blendConfig", [None, {"b1": {"tables": ["a"], "blendOn": []}}], ids=["no blends", "other blends"])
def test_getFieldsFromSourcesForAnUnknownNameIsNotFound(storage, fields, blendConfig):
    storage.putJson(PROJECT, "metadata.json", {"a": {"columns": []}})
    if blendConfig is not None:
        storage.putJson(PROJECT, "blendConfig.json", blendConfig)

    _assertTableNotFound(fields("missing"), "missing")


def test_getFieldsFromSourcesForABlendOfADeletedTableNamesThatTable(storage, fields):
    storage.putJson(PROJECT, "metadata.json", {"a": {"columns": [{"name": "id", "type": "int64"}]}})
    storage.putJson(PROJECT, "blendConfig.json", {"b1": {"tables": ["a", "deleted"], "blendOn": ["id"]}})

    _assertTableNotFound(fields("b1"), "deleted")


def test_getFieldsFromSourcesForAnInactiveTableIsForbidden(storage, fields):
    storage.putJson(PROJECT, "metadata.json", {"a": {"columns": [], "isActive": False}})

    assert fields("a").status_code == 403


def test_getFieldsFromSourcesStillFailsWhenStorageRefusesTheRead(storage, fields, monkeypatch):
    storage.putJson(PROJECT, "metadata.json", {"a": {"columns": []}})
    monkeypatch.setenv("SUPABASE_KEY", "anon-key")

    assert fields("a").status_code == 500


# --- dashboardService -----------------------------------------------------


def _dashboard():
    return {"page1": {"name": "Main", "widgets": [{"id": "w1", "layout": {"x": 0}, "query": "q1"}]}}


def test_getAllColumnsReadsEachTable(storage, client):
    storage.put(PROJECT, "sales.parquet", _parquet({"amount": [1.5, 2.5]}))

    columns = dashboardModule.dashboardService.getAllColumns(PROJECT)

    assert columns["sales"][0]["columnName"] == "amount"
    assert columns["sales"][0]["max"] == 2.5
    _assertAuthenticated(storage, "sales.parquet")


def test_createPageKeepsExistingPages(storage, client):
    storage.putJson(PROJECT, "dashboardConfig.json", _dashboard())

    pageId = dashboardModule.dashboardService.createPage(types.SimpleNamespace(projectId=PROJECT, pageName="New"))

    assert set(client.uploads["dashboardConfig.json"]) == {"page1", pageId}
    _assertAuthenticated(storage, "dashboardConfig.json")


def test_getAllPages(storage, client):
    storage.putJson(PROJECT, "dashboardConfig.json", _dashboard())

    assert dashboardModule.dashboardService.getAllPages(PROJECT) == [{"pageName": "Main", "pageId": "page1"}]
    _assertAuthenticated(storage, "dashboardConfig.json")


def test_exportToDashboardAppendsToTheStoredPage(storage, client):
    storage.putJson(PROJECT, "dashboardConfig.json", _dashboard())
    details = types.SimpleNamespace(
        projectId=PROJECT, page="page1", chartType="bar", title="t", label="l", xLabels="x",
        yLabels="y", data={}, map=None, layout={}, generatedCode="code", stacked=None,
    )

    dashboardModule.dashboardService.exportToDashboard(details)

    assert len(client.uploads["dashboardConfig.json"]["page1"]["widgets"]) == 2
    _assertAuthenticated(storage, "dashboardConfig.json")


def _twoPages():
    return {
        "page1": {"name": "Main", "widgets": [
            {"id": "w1", "chartType": "bar", "title": "Revenue", "data": {"a": [1]}, "query": "q1",
             "layout": {"x": 6, "y": 4, "w": 6, "h": 5}, "generatedCode": "code"},
        ]},
        "page2": {"name": "Other", "widgets": [
            {"id": "w2", "layout": {"x": 0, "y": 0, "w": 12, "h": 3}},
            {"id": "w3", "layout": {"x": 0, "y": 3, "w": 4, "h": 6}},
        ]},
    }


def _copy(widgetId="w1", sourcePage="page1", targetPage="page2"):
    return types.SimpleNamespace(projectId=PROJECT, sourcePage=sourcePage, widgetId=widgetId, targetPage=targetPage)


def test_copyWidgetCopiesItBelowTheOtherPagesLastWidget(storage, client):
    storage.putJson(PROJECT, "dashboardConfig.json", _twoPages())

    newId = dashboardModule.dashboardService.copyWidget(_copy())

    saved = client.uploads["dashboardConfig.json"]
    copy = saved["page2"]["widgets"][-1]
    original = _twoPages()["page1"]["widgets"][0]
    assert newId == copy["id"] and newId != "w1"
    assert {k: v for k, v in copy.items() if k not in ("id", "layout")} == {k: v for k, v in original.items() if k not in ("id", "layout")}
    assert copy["layout"] == {"x": 0, "y": 9, "w": 6, "h": 5}
    assert saved["page1"] == _twoPages()["page1"]
    _assertAuthenticated(storage, "dashboardConfig.json")


def test_copyWidgetToAnEmptyPageStartsAtTheTop(storage, client):
    pages = _twoPages()
    pages["page2"]["widgets"] = []
    storage.putJson(PROJECT, "dashboardConfig.json", pages)

    dashboardModule.dashboardService.copyWidget(_copy())

    assert client.uploads["dashboardConfig.json"]["page2"]["widgets"][0]["layout"] == {"x": 0, "y": 0, "w": 6, "h": 5}


@pytest.mark.parametrize("details,status", [
    (_copy(targetPage="page1"), 400),
    (_copy(widgetId="missing"), 404),
    (_copy(sourcePage="missing"), 404),
    (_copy(targetPage="missing"), 404),
])
def test_copyWidgetRefusesAndSavesNothing(storage, client, details, status):
    storage.putJson(PROJECT, "dashboardConfig.json", _twoPages())

    with pytest.raises(CustomException) as refused:
        dashboardModule.dashboardService.copyWidget(details)

    assert refused.value.statusCode == status
    assert "dashboardConfig.json" not in client.uploads


def test_copyWidgetAnswers404WhenTheProjectHasNoDashboard(storage, client):
    with pytest.raises(CustomException) as refused:
        dashboardModule.dashboardService.copyWidget(_copy())

    assert refused.value.statusCode == 404
    assert client.uploads == {}


def test_copyWidgetDropsTheOriginalsGridKey(storage, client):
    # The client builds grid items as {i: widget.id, ...layout}, so a stored "i" would give the copy the original's key.
    pages = _twoPages()
    pages["page1"]["widgets"][0]["layout"]["i"] = "w1"
    storage.putJson(PROJECT, "dashboardConfig.json", pages)

    dashboardModule.dashboardService.copyWidget(_copy())

    assert client.uploads["dashboardConfig.json"]["page2"]["widgets"][-1]["layout"] == {"x": 0, "y": 9, "w": 6, "h": 5}


def test_getDataReturnsTheStoredPage(storage, client):
    storage.putJson(PROJECT, "dashboardConfig.json", _dashboard())
    details = types.SimpleNamespace(projectId=PROJECT, page="page1", filters=None, refresh=False)

    assert dashboardModule.dashboardService.getData(details)["name"] == "Main"
    _assertAuthenticated(storage, "dashboardConfig.json")


def test_editWidgetPositionChangesTheStoredPage(storage, client):
    storage.putJson(PROJECT, "dashboardConfig.json", _dashboard())
    details = types.SimpleNamespace(projectId=PROJECT, pageId="page1", pageName="Renamed", widgets=[{"id": "w1", "layout": {"x": 9}}])

    page = dashboardModule.dashboardService.editWidgetPosition(details)

    assert page["name"] == "Renamed" and page["widgets"][0]["layout"] == {"x": 9}
    _assertAuthenticated(storage, "dashboardConfig.json")


def test_deleteDashboardElementReconcilesInsights(storage, client):
    storage.putJson(PROJECT, "dashboardConfig.json", _dashboard())
    storage.putJson(PROJECT, "insights.json", {"insights": [{"query": "q1", "isCharted": True}]})
    details = types.SimpleNamespace(projectId=PROJECT, deletionObject="widget", id="w1")

    dashboardModule.dashboardService.deleteDashboardElement(details)

    assert client.uploads["dashboardConfig.json"]["page1"]["widgets"] == []
    assert client.uploads["insights.json"]["insights"][0]["isCharted"] is False
    _assertAuthenticated(storage, "dashboardConfig.json", "insights.json")


# --- dataLoadService ------------------------------------------------------


def test_deleteTableRemovesItFromStoredMetadata(storage, client):
    storage.putJson(PROJECT, "metadata.json", {"a": {}, "b": {}})

    dataLoadModule.dataLoadService.deleteTable(types.SimpleNamespace(projectId=PROJECT, tableName="a"))

    assert client.uploads["metadata.json"] == {"b": {}}
    _assertAuthenticated(storage, "metadata.json")


# --- managementService ----------------------------------------------------


def test_attributeInfoReadsTheParquetSchema(storage, client):
    storage.put(PROJECT, "sales.parquet", _parquet({"amount": [1, 2, 3]}))

    info, shape, _ = managementModule.managementService._attributeInfoFunc(PROJECT, "sales")

    assert shape == [3, 1] and "amount" in info
    _assertAuthenticated(storage, "sales.parquet")


def test_attributeInfoDecodesOneRowForItsSample(storage, client, monkeypatch):
    storage.put(PROJECT, "sales.parquet", _parquet({"amount": [7, 8, 9]}))

    def refuse(*_args, **_kwargs):
        raise AssertionError("the sample decoded a whole row group")

    monkeypatch.setattr(pq.ParquetFile, "read_row_group", refuse)

    info, *_ = managementModule.managementService._attributeInfoFunc(PROJECT, "sales")

    assert "SAMPLE ROW:\n" in info


def test_attributeInfoSaysSoWhenATableHasNoRows(storage, client):
    storage.put(PROJECT, "sales.parquet", _parquet({"amount": pl.Series([], dtype=pl.Int64)}))

    info, shape, _ = managementModule.managementService._attributeInfoFunc(PROJECT, "sales")

    assert shape == [0, 1]
    assert "SAMPLE ROW: (no rows)\n" in info


def test_validateTableNameAvailableStillRejectsATakenName(storage, client):
    storage.putJson(PROJECT, "metadata.json", {"sales": {}})

    with pytest.raises(CustomException) as caught:
        managementModule.managementService.validateTableNameAvailable(PROJECT, "sales")

    assert caught.value.statusCode == 409
    _assertAuthenticated(storage, "metadata.json")


BASIC_SALES = {
    "description": "", "shape": [2, 2], "isActive": True, "sample_row": {"amount": 1, "region": "North"},
    "columns": [{"name": "amount", "type": "int64", "description": ""}, {"name": "region", "type": "large_string", "description": ""}],
}


def _modelAnswers(monkeypatch, answer):
    """The metadata model answers with this text, or raises it."""
    invoke = MagicMock(side_effect=answer) if isinstance(answer, Exception) else MagicMock(return_value=answer)
    generator = MagicMock()
    generator.getMetadataChain.return_value.invoke = invoke
    monkeypatch.setattr(managementModule.managementService, "metadataGenerator", generator, raising=False)


@pytest.mark.parametrize("answer", [RuntimeError("model is down"), "not json", "{}"], ids=["model down", "unreadable answer", "table left out"])
def test_aLoadedTableIsListedWithoutDescriptionsWhenTheModelFails(storage, client, monkeypatch, answer):
    storage.put(PROJECT, "sales.parquet", _parquet({"amount": [1, 2], "region": ["North", "South"]}))
    storage.putJson(PROJECT, "metadata.json", {"older": {"description": "kept"}})
    _modelAnswers(monkeypatch, answer)

    added = managementModule.managementService.generateMetadataForTables(PROJECT, ["sales"])

    assert added == {"sales": BASIC_SALES}
    assert client.uploads["metadata.json"] == {"older": {"description": "kept"}, "sales": BASIC_SALES}


def test_aTableTheModelLeftOutDoesNotCostTheOthersTheirDescriptions(storage, client, monkeypatch):
    for name in ("sales", "costs"):
        storage.put(PROJECT, f"{name}.parquet", _parquet({"amount": [1, 2], "region": ["North", "South"]}))
    _modelAnswers(monkeypatch, json.dumps({"costs": {"description": "Costs", "columns": []}}))

    added = managementModule.managementService.generateMetadataForTables(PROJECT, ["sales", "costs"])

    assert added["costs"]["description"] == "Costs"
    assert added["sales"] == BASIC_SALES


def test_aSaveThatLandsWhileAnUndescribedTableIsReadIsKept(storage, client, monkeypatch):
    storage.put(PROJECT, "sales.parquet", _parquet({"amount": [1, 2], "region": ["North", "South"]}))
    storage.putJson(PROJECT, "metadata.json", {"older": {"isActive": True}})
    _modelAnswers(monkeypatch, RuntimeError("model is down"))
    otherSave = {"older": {"isActive": False}, "uploadedMeanwhile": {"description": "Described"}}
    readTable, reads = managementModule.readTableBytes, []

    def readWhileAnotherRequestSaves(projectId, tableName):
        reads.append(tableName)
        if len(reads) == 2:  # the first read is for the model, the second for the basic entry
            storage.putJson(PROJECT, "metadata.json", otherSave)
        return readTable(projectId, tableName)

    monkeypatch.setattr(managementModule, "readTableBytes", readWhileAnotherRequestSaves)

    managementModule.managementService.generateMetadataForTables(PROJECT, ["sales"])

    assert reads == ["sales", "sales"]
    assert client.uploads["metadata.json"] == {**otherSave, "sales": BASIC_SALES}


@pytest.mark.parametrize("answer", [json.dumps({"costs": {"description": "Costs", "columns": []}}), RuntimeError("model is down")],
                         ids=["model left it out", "model down"])
def test_aTableThatCannotBeReadDoesNotHideTheOthers(storage, client, monkeypatch, answer):
    storage.put(PROJECT, "costs.parquet", _parquet({"amount": [1]}))
    _modelAnswers(monkeypatch, answer)

    added = managementModule.managementService.generateMetadataForTables(PROJECT, ["unreadable", "costs"])

    assert list(added) == list(client.uploads["metadata.json"]) == ["costs"]


def test_aLoadWithNothingToListFailsAndWritesNothing(storage, client, monkeypatch):
    _modelAnswers(monkeypatch, RuntimeError("model is down"))

    with pytest.raises(CustomException):
        managementModule.managementService.generateMetadataForTables(PROJECT, ["unreadable"])

    assert client.uploads == {}


def test_aFailedModelNeverReplacesAStoredDescription(storage, client, monkeypatch):
    storage.put(PROJECT, "sales.parquet", _parquet({"amount": [1]}))
    storage.putJson(PROJECT, "metadata.json", {"sales": {"description": "written by the user"}})
    _modelAnswers(monkeypatch, RuntimeError("model is down"))

    managementModule.managementService.generateMetadataForTables(PROJECT, ["sales"])

    assert client.uploads["metadata.json"] == {"sales": {"description": "written by the user"}}


def test_generateMetadataForTablesPreservesTheStoredActiveFlag(storage, client, monkeypatch):
    storage.putJson(PROJECT, "metadata.json", {"sales": {"isActive": False}})
    monkeypatch.setattr(managementModule.managementService, "_generateMetadata", lambda **_kw: {"sales": {"isActive": True}})

    managementModule.managementService.generateMetadataForTables(PROJECT, ["sales"])

    assert client.uploads["metadata.json"]["sales"]["isActive"] is False
    _assertAuthenticated(storage, "metadata.json")


SUPPLY_CHAIN = {"domain": "supplychain", "importantKpis": [{"name": "OTIF", "description": "On time in full."}], "northStar": "OTIF"}


def _assertDomainRead(storage):
    """The only domain-bucket read is the project's profile, through the authenticated route."""
    reads = [r for r in storage.requests if "DomainSpecificKpis" in r["path"]]
    assert [r["path"] for r in reads] == ["/storage/v1/object/DomainSpecificKpis/supplychain.json"]
    assert reads[0]["authorization"] == f"Bearer {SERVICE_KEY}"


def _supplyChainProject(storage, client, monkeypatch, profile=None):
    storage.putJson(PROJECT, "metadata.json", {"sales": {"isActive": True}})
    if profile is not None:
        storage.objects["DomainSpecificKpis/supplychain.json"] = json.dumps(profile).encode("utf-8")
    monkeypatch.setattr(client, "table", lambda _name: _EmptyQuery([{"domainExpert": "supplychain"}]))


def _chains(monkeypatch):
    payloads = {}

    class Chain:
        def __init__(self, name):
            self.name = name

        def invoke(self, payload, config=None):
            payloads[self.name] = payload
            return '{"k": "What is OTIF by week?"}' if self.name == "DOMAINKPIMAPPER" else '{"a": "How are sales?"}'

    monkeypatch.setattr(managementModule, "buildLlmChain", lambda name, _prompt: Chain(name))
    return payloads


def test_generateRawInsightsMapsTheDomainProfileReadWithTheKey(storage, client, monkeypatch):
    _supplyChainProject(storage, client, monkeypatch, SUPPLY_CHAIN)
    payloads = _chains(monkeypatch)

    raw = managementModule.managementService._generateRawInsights(PROJECT)

    assert raw == [{"query": "What is OTIF by week?"}, {"query": "How are sales?"}]
    assert payloads["DOMAINKPIMAPPER"]["domainProfile"] == SUPPLY_CHAIN
    assert payloads["INSIGHTGENERATOR"]["metadata"] == {"sales": {"isActive": True}}
    _assertDomainRead(storage)


def test_generateRawInsightsWithoutADomainProfileLogsAndKeepsTheGenericInsights(storage, client, monkeypatch):
    _supplyChainProject(storage, client, monkeypatch)
    payloads = _chains(monkeypatch)
    logger = MagicMock()
    monkeypatch.setattr(managementModule, "logger", logger)

    raw = managementModule.managementService._generateRawInsights(PROJECT)

    assert raw == [{"query": "How are sales?"}]
    assert "DOMAINKPIMAPPER" not in payloads
    assert "supplychain" in str(logger.warning.call_args)
    _assertDomainRead(storage)


def test_getInsights(storage, client):
    storage.putJson(PROJECT, "insights.json", {"insights": [{"id": 1}]})

    assert managementModule.managementService.getInsights(PROJECT) == {"insights": [{"id": 1}]}
    _assertAuthenticated(storage, "insights.json")


def test_getInsightsIsEmptyBeforeKpisAreGenerated(storage, client):
    assert managementModule.managementService.getInsights(PROJECT) == {"insights": []}


def test_getInsightsStillFailsWhenStorageRefusesTheRead(storage, client, monkeypatch):
    storage.putJson(PROJECT, "insights.json", {"insights": [{"id": 1}]})
    monkeypatch.setenv("SUPABASE_KEY", "anon-key")

    with pytest.raises(CustomException):
        managementModule.managementService.getInsights(PROJECT)


def test_generateMetadataKeepsStoredMetadataWhenNothingChanged(storage, client):
    storage.putJson(PROJECT, "metadata.json", {"sales": {"isActive": True}})

    assert managementModule.managementService.generateMetadata(PROJECT) == {"sales": {"isActive": True}}
    _assertAuthenticated(storage, "metadata.json")


def test_getMetadata(storage, client):
    storage.putJson(PROJECT, "metadata.json", {"sales": {"description": "d", "shape": [1, 1], "columns": []}})

    tables = managementModule.managementService.getMetadata(PROJECT)["tables"]

    assert tables[0]["tableName"] == "sales" and tables[0]["tableDesc"] == "d"
    _assertAuthenticated(storage, "metadata.json")


def test_editMetadataChangesTheStoredDescription(storage, client):
    storage.putJson(PROJECT, "metadata.json", {"sales": {"description": "old"}})
    details = types.SimpleNamespace(projectId=PROJECT, tableName="sales", tableDescription="new", columnName=None, columnDescription=None)

    assert managementModule.managementService.editMetadata(details)["sales"]["description"] == "new"
    _assertAuthenticated(storage, "metadata.json")


def test_toggleTableActiveFlipsTheStoredFlag(storage, client):
    storage.putJson(PROJECT, "metadata.json", {"sales": {"isActive": True}})

    assert managementModule.managementService.toggleTableActive(PROJECT, "sales")["isActive"] is False
    _assertAuthenticated(storage, "metadata.json")


def test_getReport(storage, client):
    storage.putJson(PROJECT, "generatedReport.json", {"sales": "<html></html>"})

    assert managementModule.managementService.getReport(PROJECT, "sales") == "<html></html>"
    _assertAuthenticated(storage, "generatedReport.json")


# --- utilityService -------------------------------------------------------


def test_loadDashboardInsightsFile(storage, client):
    storage.putJson(PROJECT, "dashboardInsights.json", [{"id": 1}])

    assert utilityModule.utilityService._loadDashboardInsightsFile(PROJECT) == [{"id": 1}]
    _assertAuthenticated(storage, "dashboardInsights.json")


# --- transformationService ------------------------------------------------


def _transformationService(storage):
    service = transformationModule.TransformationService()
    service.supabase = _FakeClient(storage)
    service._redis_client = lambda: MagicMock(get=lambda _key: None)
    return service


def test_transformationMetadataIsReadWithTheServiceKey(storage):
    storage.putJson(PROJECT, "metadata.json", {"sales": {"isActive": True}, "off": {"isActive": False}})

    metadata = asyncio.run(_transformationService(storage)._get_metadata(PROJECT))

    assert list(metadata) == ["sales"]
    _assertAuthenticated(storage, "metadata.json")


def test_transformationCannotOverwriteABaseTable(storage):
    storage.putJson(PROJECT, "metadata.json", {"sales": {}})
    storage.put(PROJECT, "sales.parquet", b"table")

    with pytest.raises(CustomException) as caught:
        _transformationService(storage)._validate_transformation_table_name(PROJECT, "sales", currentTransformationId="t1")

    assert caught.value.statusCode == 409
    _assertAuthenticated(storage, "metadata.json")


# --- reportingService -----------------------------------------------------


def _reportingService(storage, monkeypatch):
    service = reportingModule.ReportingService.__new__(reportingModule.ReportingService)
    service.client = _FakeClient(storage)
    service._httpClient = httpx.AsyncClient(timeout=20)
    service._metadataCache = {}
    service._metadataCacheTtl = 30.0
    service._redis = MagicMock(get=lambda _key: None)
    monkeypatch.setattr(reportingModule, "updateProjectModifiedAt", lambda *_args: None)
    monkeypatch.setattr(initMethods, "classify_table_size", lambda *_args: {"size_class": "small", "hint": ""})
    return service


def test_reportingProjectMetadata(storage, monkeypatch):
    storage.putJson(PROJECT, "metadata.json", {"sales": {"isActive": True}})

    metadata = asyncio.run(_reportingService(storage, monkeypatch)._getProjectMetadata(PROJECT))

    assert list(metadata) == ["sales"]
    _assertAuthenticated(storage, "metadata.json")


@pytest.mark.parametrize("fileName", ["insights.json", "dashboardConfig.json", "blendConfig.json"])
def test_reportingFetchesEachConfigFile(storage, monkeypatch, fileName):
    storage.putJson(PROJECT, fileName, {"stored": True})
    service = _reportingService(storage, monkeypatch)

    assert asyncio.run(service._fetchJson(service._projectMetadataUrl(PROJECT, fileName))) == {"stored": True}
    _assertAuthenticated(storage, fileName)


def test_getQueries(storage, monkeypatch):
    storage.putJson(PROJECT, "queryConfig.json", {"q1": "text"})

    assert asyncio.run(_reportingService(storage, monkeypatch).getQueries(PROJECT)) == {"q1": "text"}
    _assertAuthenticated(storage, "queryConfig.json")


def test_saveQueryKeepsStoredQueries(storage, monkeypatch):
    storage.putJson(PROJECT, "queryConfig.json", {"q1": "text"})
    service = _reportingService(storage, monkeypatch)

    queryId = asyncio.run(service.saveQuery(types.SimpleNamespace(projectId=PROJECT, query="new")))

    assert service.client.uploads["queryConfig.json"] == {"q1": "text", queryId: "new"}
    _assertAuthenticated(storage, "queryConfig.json")


def test_deleteQueryRemovesFromStoredQueries(storage, monkeypatch):
    storage.putJson(PROJECT, "queryConfig.json", {"q1": "text", "q2": "keep"})
    service = _reportingService(storage, monkeypatch)

    asyncio.run(service.deleteQuery(types.SimpleNamespace(projectId=PROJECT, queryId="q1")))

    assert service.client.uploads["queryConfig.json"] == {"q2": "keep"}
    _assertAuthenticated(storage, "queryConfig.json")


# --- nubrix components ----------------------------------------------------


def test_insightContextBuilderLoadsAProjectFile(storage):
    storage.putJson(PROJECT, "metadata.json", {"sales": {}})
    builder = InsightContextBuilder.__new__(InsightContextBuilder)
    builder.config = types.SimpleNamespace(storageBucket="AnalyticsHub")
    builder.client = _FakeClient(storage)

    assert builder._loadJsonFromStorage(PROJECT, "metadata.json") == {"sales": {}}
    _assertAuthenticated(storage, "metadata.json")


def _domainContextBuilder(storage):
    builder = InsightContextBuilder.__new__(InsightContextBuilder)
    builder.client = _FakeClient(storage, rows=[{"domainExpert": "supplychain"}])
    return builder


def test_insightContextBuilderReadsTheDomainProfileWithTheKey(storage):
    storage.objects["DomainSpecificKpis/supplychain.json"] = json.dumps(SUPPLY_CHAIN).encode("utf-8")

    context = _domainContextBuilder(storage)._loadDomainContext(PROJECT)

    assert context == {"profile": SUPPLY_CHAIN, "playbook": {"northStar": "OTIF"}}
    _assertDomainRead(storage)


def test_insightContextBuilderWithoutADomainProfileLogsAndHasNoDomainContext(storage, monkeypatch):
    logger = MagicMock()
    monkeypatch.setitem(InsightContextBuilder._loadDomainContext.__globals__, "logger", logger)

    assert _domainContextBuilder(storage)._loadDomainContext(PROJECT) == {}
    assert "supplychain" in str(logger.warning.call_args)
    _assertDomainRead(storage)


def test_reportGeneratorListsActiveTables(storage):
    storage.putJson(PROJECT, "metadata.json", {"on": {}, "off": {"isActive": False}})
    generator = reportGeneratorModule.ReportGenerator.__new__(reportGeneratorModule.ReportGenerator)

    assert generator.getAllTables(PROJECT) == ["on"]
    _assertAuthenticated(storage, "metadata.json")


def test_reportGeneratorProfilesAStoredTable(storage, monkeypatch):
    storage.put(PROJECT, "sales.parquet", _parquet({"amount": [1, 2]}))
    profiled = {}

    class Report:
        def __init__(self, frame, title):
            profiled["rows"] = len(frame.index)

        def to_html(self):
            return (
                '<button id="tab-overview-reproduction"></button><div id="tab-pane-overview-reproduction"></div>'
                '<p class="text-body-secondary text-end"></p><footer></footer><main>report</main>'
            )

    monkeypatch.setattr(reportGeneratorModule, "ProfileReport", Report)
    generator = reportGeneratorModule.ReportGenerator.__new__(reportGeneratorModule.ReportGenerator)

    assert "report" in generator.getProfilingReport(PROJECT, "sales")
    assert profiled["rows"] == 2
    _assertAuthenticated(storage, "sales.parquet")


# --- data layer -----------------------------------------------------------


@pytest.fixture
def coldDataCache(monkeypatch):
    initMethods.invalidate_data_cache()
    monkeypatch.setattr(initMethods, "_fetch_data_from_redis", lambda *_args: None)
    monkeypatch.setattr(initMethods, "_store_to_redis", lambda *_args: None)
    yield
    initMethods.invalidate_data_cache()


@pytest.mark.parametrize("read, rows", [
    (lambda: initMethods.fetch_data(PROJECT, "sales"), lambda frame: len(frame.index)),
    (lambda: initMethods.fetch_data_pl(PROJECT, "sales"), lambda frame: frame.height),
    (lambda: initMethods.scan_data(PROJECT, "sales"), lambda frame: frame.collect().height),
], ids=["fetch_data", "fetch_data_pl", "scan_data"])
def test_dataLayerColdPathReadsWithTheServiceKey(storage, coldDataCache, read, rows):
    storage.put(PROJECT, "sales.parquet", _parquet({"amount": [1, 2, 3]}))

    assert rows(read()) == 3
    _assertAuthenticated(storage, "sales.parquet")


# --- viewTable ------------------------------------------------------------


def _viewTable(tableName="sales", page=1, pageSize=2):
    original = manager.requireProjectOwner
    manager.requireProjectOwner = lambda *_args: None
    try:
        return asyncio.run(manager.viewTable(PROJECT, tableName, page=page, pageSize=pageSize, user=MagicMock(userId="user_1")))
    finally:
        manager.requireProjectOwner = original


def test_viewTablePagesAPrivateTable(storage):
    storage.put(PROJECT, "sales.parquet", _parquet({"amount": [1, 2, 3, 4, 5]}))

    body = json.loads(_viewTable(page=2).body)

    assert body["rows"] == [{"amount": 3}, {"amount": 4}]
    assert body["pagination"]["totalRows"] == 5
    assert body["pagination"]["totalPages"] == 3


def test_viewTableErrorCarriesNoCredential(storage, monkeypatch):
    monkeypatch.setenv("SUPABASE_KEY", "wrong-key")

    with pytest.raises(HTTPException) as caught:
        _viewTable()

    detail = json.dumps(caught.value.detail)
    assert caught.value.status_code == 500
    assert caught.value.detail["message"] == "Failed to read table."
    assert "wrong-key" not in detail


def test_viewTableErrorKeepsTheStoragePathInTheLogOnly(storage, monkeypatch):
    monkeypatch.setenv("SUPABASE_KEY", "wrong-key")
    lines = []
    monkeypatch.setattr(exceptionHandler.logger, "log", lambda _level, message: lines.append(message))

    with pytest.raises(HTTPException) as caught:
        _viewTable()

    path = f"/AnalyticsHub/{PROJECT}/sales.parquet"
    assert path not in json.dumps(caught.value.detail)
    assert path in " ".join(lines)


def test_viewTableReadsNoMoreThanItNeeds(storage):
    frame = {f"c{i}": [str(j) for j in range(2000)] for i in range(3)}
    buffer = io.BytesIO()
    pl.DataFrame(frame).write_parquet(buffer, row_group_size=200)
    storage.put(PROJECT, "sales.parquet", markedParquet(buffer.getvalue(), PROJECT, "sales"))

    _viewTable(page=1, pageSize=10)

    assert all(r["range"] for r in storage.requests if r["method"] == "GET")


def test_viewTableForAMissingTableIsNotFound(storage):
    with pytest.raises(HTTPException) as caught:
        _viewTable(tableName="missing")

    assert caught.value.status_code == 404
    assert caught.value.detail["message"] == "Table 'missing' not found."


def test_viewTableRefusesAPathOutOfTheProject(storage):
    with pytest.raises(HTTPException):
        _viewTable(tableName="../other")

    assert storage.requests == []


# --- guard ----------------------------------------------------------------


def _sourceFiles():
    for folder in ("api", "nubrix", "utils"):
        yield from (REPOSITORY / folder).rglob("*.py")


def test_noSourceFileStillReadsTheBucketWithoutCredentials():
    offenders = []
    for path in _sourceFiles():
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            if re.search(r"(?<!DOMAIN_)FILE_URL|object/public/AnalyticsHub", line):
                offenders.append(f"{path.name}:{number}")
            elif "urlopen(" in line:
                offenders.append(f"{path.name}:{number}")

    assert offenders == []


def test_noSourceFileBuildsAPublicUrlForTheBucketThroughTheStorageClient():
    offenders = [path.name for path in _sourceFiles() if "get_public_url" in path.read_text(encoding="utf-8")]

    assert offenders == []
