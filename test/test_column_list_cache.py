"""The dashboard's column list is kept per table file, and answers exactly as a fresh read does."""

import datetime
import hashlib
import io
from unittest.mock import MagicMock

import numpy as np
import orjson
import pandas as pd
import pytest

from api.services import dashboardService as dashboardModule
from api.services import managementService as managementModule
from test.privateStorageFixtures import SERVICE_KEY, FakePrivateStorage, markedParquet
from test.test_table_schemas import FakeRedis
from utils import tableSchemas

PROJECT = "11111111-2222-4333-8444-555555555555"


@pytest.fixture
def storage(monkeypatch):
    fake = FakePrivateStorage()
    monkeypatch.setenv("SUPABASE_URL", fake.url)
    monkeypatch.setenv("SUPABASE_KEY", SERVICE_KEY)

    def listing(_client, projectId):
        prefix = f"AnalyticsHub/{projectId}/"
        return [
            {"name": key[len(prefix):], "id": key, "updated_at": "2026-12-23T00:00:00Z", "metadata": {"eTag": hashlib.md5(body).hexdigest()}}
            for key, body in fake.objects.items() if key.startswith(prefix)
        ]

    monkeypatch.setattr(dashboardModule, "listProjectFiles", listing)
    yield fake
    fake.close()


@pytest.fixture
def redisFake(monkeypatch):
    fake = FakeRedis()
    monkeypatch.setattr(tableSchemas, "_client", lambda: fake)
    return fake


def _put(storage, table: str, frame: pd.DataFrame) -> None:
    body = io.BytesIO()
    frame.to_parquet(body, index=False)
    storage.put(PROJECT, f"{table}.parquet", markedParquet(body.getvalue(), PROJECT, table))


def _everyKindOfColumn() -> pd.DataFrame:
    dates = pd.Series(pd.to_datetime(["2024-01-31 10:00", None, "2023-05-01 00:00", "2024-01-31 10:00"])).astype("datetime64[ns]")
    return pd.DataFrame({
        "whole": [3, 1, 2, 3], "wholeWithBlanks": pd.array([5, None, 2**53 + 1, 5], "Int64"), "allBlank": pd.array([None] * 4, "Int64"),
        "unsigned": pd.array([2**64 - 1, None, 1, 1], "UInt64"), "decimal": [0.1, np.nan, 1e-7, np.inf], "small": np.array([0.1, 2, 3, 4], "float32"),
        "text": ["b", None, "None", "a é\U0001f600"], "blankText": [None] * 4, "flag": [True, False, True, True], "flagWithBlanks": [True, None, False, True],
        "kind": pd.Categorical(["x", None, "y", "x"]), "when": dates, "whenZoned": dates.dt.tz_localize("Asia/Kolkata"),
        "day": [datetime.date(2024, 1, 2), None, datetime.date(2023, 1, 2), None],
    })


def _answer() -> bytes:
    """The answer as the route serialises it."""
    return orjson.dumps(dashboardModule.dashboardService.getAllColumns(PROJECT), option=orjson.OPT_NON_STR_KEYS | orjson.OPT_SERIALIZE_NUMPY)


def test_columnsAreReadAgainOnlyForAChangedTable(storage, redisFake):
    _put(storage, "every", _everyKindOfColumn())
    _put(storage, "sales", pd.DataFrame({"amount": [1.5, 2.5]}))

    first = _answer()
    assert sorted(path.rpartition("/")[2] for path in storage.pathsRead()) == ["every.parquet", "sales.parquet"]
    fresh = {table: dashboardModule.dashboardService._getDataTypes(PROJECT, table) for table in ("every", "sales")}
    assert first == orjson.dumps(fresh, option=orjson.OPT_SERIALIZE_NUMPY)

    storage.requests.clear()
    assert _answer() == first
    assert storage.pathsRead() == []

    _put(storage, "sales", pd.DataFrame({"amount": [9.5]}))
    changed = orjson.loads(_answer())
    assert [path.rpartition("/")[2] for path in storage.pathsRead()] == ["sales.parquet"]
    assert changed["sales"] == [{"columnName": "amount", "type": "float64", "min": 9.5, "max": 9.5}]
    assert changed["every"] == orjson.loads(first)["every"]


def test_deletingAProjectDropsItsColumns(storage, redisFake, monkeypatch):
    _put(storage, "sales", pd.DataFrame({"city": ["Pune"]}))
    _answer()
    assert redisFake.store

    monkeypatch.setattr(managementModule, "removeProjectFiles", lambda *_args: None)
    monkeypatch.setattr(managementModule, "importJobs", MagicMock())
    management = object.__new__(managementModule.ManagementService)
    management.client = MagicMock()
    management.deleteProject(PROJECT)
    assert not redisFake.store
