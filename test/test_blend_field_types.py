"""The Panel's axis lists (POST /blends/getFieldsFromSources) know the Arrow type names Parquet tables carry (ISS-062)."""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.routers import blends
from api.services import blendService as blendModule
from api.services.blendService import columnKind

PROJECT = "11111111-2222-4333-8444-555555555555"


@pytest.mark.parametrize("typeName", [
    "int8", "int16", "int32", "int64", "uint8", "uint16", "uint32", "uint64", "Int64", "UInt8",
    "halffloat", "float", "double", "float16", "float32", "float64", "Float64",
    "decimal128(10, 2)", "decimal256(40, 5)", "decimal32(5, 2)", "decimal64(12, 3)", " double ", "\tDOUBLE",
])
def test_numericTypeNamesAreNumerical(typeName):
    assert columnKind(typeName) == "numerical"


@pytest.mark.parametrize("typeName", [
    "timestamp[s]", "timestamp[ms]", "timestamp[us]", "timestamp[ns]", "timestamp[ns, tz=UTC]",
    "timestamp[us, tz=Asia/Kolkata]", "date32[day]", "date64[ms]",
    "datetime64[ns]", "datetime64[us]", "datetime64[ns, UTC]", "datetime64[ns, tz]", "\tTIMESTAMP[us]",
])
def test_dateAndTimestampTypeNamesAreDatetime(typeName):
    assert columnKind(typeName) == "datetime"


@pytest.mark.parametrize("typeName", [
    "bool", "boolean", "string", "large_string", "string_view", "utf8", "large_utf8", "object", "category",
    "str", "string[pyarrow]", "dictionary<values=string, indices=int8, ordered=0>",
])
def test_textAndFlagTypeNamesAreCategorical(typeName):
    assert columnKind(typeName) == "categorical"


@pytest.mark.parametrize("typeName", [
    "time64[us]", "duration[s]", "binary", "list<item: int64>", "struct<a: int64>", "null", "", None,
    "interval[int64, right]", "period[M]", "timedelta64[ns]",
])
def test_typesNoAxisCanUseAreLeftOut(typeName):
    assert columnKind(typeName) is None


@pytest.fixture
def fieldsFor(monkeypatch):
    stored = {}
    monkeypatch.setattr(blendModule, "readJson", lambda projectId, name: stored[name])

    class _Bucket:
        def list(self, path, options=None):
            return [{"name": name} for name in stored]

    class _Storage:
        def from_(self, bucket):
            return _Bucket()

    monkeypatch.setattr(blendModule.blendService, "client", type("Client", (), {"storage": _Storage()})())
    app = FastAPI()
    app.include_router(blends.router)
    app.dependency_overrides[blends.requireProductAccess] = lambda: object()
    monkeypatch.setattr(blends, "requireProjectOwner", lambda projectId, user: None)
    http = TestClient(app)

    def post(tableName, metadata, blendConfig=None):
        stored.clear()
        stored["metadata.json"] = metadata
        if blendConfig is not None:
            stored["blendConfig.json"] = blendConfig
        response = http.post("/getFieldsFromSources", json={"projectId": PROJECT, "tableName": tableName})
        assert response.status_code == 200, response.text
        return response.json()

    return post


def _table(**types):
    return {"columns": [{"name": name, "type": typeName} for name, typeName in types.items()], "isActive": True}


PARQUET_TABLE = _table(
    tenure="int64", monthly="double", money="decimal128(10, 2)", plan="string", churned="bool",
    joined="date32[day]", lastSeen="timestamp[us, tz=UTC]", callTime="time64[us]",
)


def test_aParquetTablesDecimalAndDateColumnsAreListed(fieldsFor):
    assert fieldsFor("services", {"services": PARQUET_TABLE}) == {
        "numericalColumns": ["tenure", "monthly", "money"],
        "categoricalColumns": ["plan", "churned"],
        "datetimeColumns": ["joined", "lastSeen"],
    }


def test_aBlendOfAParquetTableAndAnOlderTableListsTheDecimalAndDateColumnsOfBoth(fieldsFor):
    older = _table(plan="object", tenure="int64", value="float64", since="datetime64[ns]")
    blendConfig = {"joined": {"tables": ["services", "older"], "blendOn": ["plan"]}}

    answer = fieldsFor("joined", {"services": PARQUET_TABLE, "older": older}, blendConfig)

    assert answer["numericalColumns"] == ["tenure_left", "monthly", "money", "tenure_right", "value"]
    assert answer["datetimeColumns"] == ["joined", "lastSeen", "since"]


def test_theOlderPandasTypeNamesAreStillListed(fieldsFor):
    table = _table(a="int64", b="float64", c="object", d="datetime64[ns]", e="category", f="bool")

    assert fieldsFor("old", {"old": table}) == {
        "numericalColumns": ["a", "b"], "categoricalColumns": ["c", "e", "f"], "datetimeColumns": ["d"],
    }


def test_aColumnWithoutATypeIsLeftOutOfATableAndABlend(fieldsFor):
    untyped = {"columns": [{"name": "x"}, {"name": "y", "type": "double"}, {"name": "plan", "type": "string"}]}
    blendConfig = {"joined": {"tables": ["untyped", "services"], "blendOn": ["plan"]}}

    assert fieldsFor("untyped", {"untyped": untyped})["numericalColumns"] == ["y"]
    blend = fieldsFor("joined", {"untyped": untyped, "services": PARQUET_TABLE}, blendConfig)
    assert "x" not in blend["numericalColumns"] + blend["categoricalColumns"] + blend["datetimeColumns"]
    assert blend["numericalColumns"][0] == "y"


def test_leftOutColumnsAreLoggedByTypeFamilyAndProjectOnly(fieldsFor, monkeypatch):
    lines = []
    monkeypatch.setattr(blendModule, "logger", type("Recorder", (), {"warning": staticmethod(lines.append)})())
    table = _table(plan="string", contact="struct<customer_email: string>", callTime="time64[us]")

    fieldsFor("services", {"services": table})
    fieldsFor("old", {"old": _table(a="int64", b="double")})

    assert lines == [f"Columns of types ['struct', 'time64'] in project {PROJECT} are left out of the Panel axis lists."]
