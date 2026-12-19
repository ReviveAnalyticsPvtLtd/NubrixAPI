"""The verified conversion of saved dashboard widgets (`scripts/convertSavedWidgets.py`).

Most tests replace the model, the workflow, the chart runs and the filtered re-runs with fakes and use an in-memory
storage client, so they are fast. Two tests run the real sandbox on the synthetic chart evaluation tables, with
recorded model replies and saved Python that really runs: one dry run (which also shows a filter spot check catching
a widget that only agrees unfiltered) and one write. Everything is synthetic.
"""

import contextlib
import copy
import datetime as dt
import json
import io
import math
import os
import threading
from pathlib import Path
from types import SimpleNamespace

import httpx
import pyarrow as pa
import pytest
import sqlglot

from nubrix.components.chartEngine import ChartFailure
from nubrix.components.chartRequest import LABEL_CAP, ChartRequest, decodeGeneratedCode, encodeGeneratedCode
from scripts import chartEval
from scripts import convertSavedWidgets as conv
from utils import sandboxRunner
from utils.sandboxSlots import BUSY_MESSAGE, SandboxBusyError

FIXTURES = Path(__file__).parent / "fixtures" / "chart_eval"
DATA = FIXTURES / "data"
STUB = FIXTURES / "modelStub.jsonl"
PROJECT = "11111111-2222-4333-8444-555555555555"
FIXTURE_KEY = "chart-eval-fixture-key"
CONFIG = "dashboardConfig.json"
NOW = dt.datetime(2026, 11, 11, 9, 0, 0, tzinfo=dt.timezone.utc)
BACKUP = "dashboardConfig.backup-20261111T090000Z.json"
METADATA = {"orders": {"shape": [4, 2], "columns": [{"name": "region", "type": "object"}, {"name": "revenue", "type": "float64"}]}}
PANEL = (
    "```python\ndef panelChart(\n    projectId: str,\n    chartType: str,\n    **kwargs\n    ):\n    print(1)\n"
    "panelChart(\n    projectId = \"p\",\n    chartType = \"bar\",\n    xAxis = \"region\",\n)\n```"
)
CHART_KEYS = ("chartType", "title", "xLabels", "yLabels", "label", "data", "map", "columns")


def _python(title):
    """Saved model-written Python whose title is a literal, as automatic dashboards save it."""
    return f"import json\ndf = fetch_data_pl('{PROJECT}', 'orders')\nprint(json.dumps({{'title': '{title}'}}))"


@pytest.fixture(autouse=True)
def noSettleWait(monkeypatch):
    """The job waits before its last read of the live config; the tests that care about the wait set it themselves."""
    monkeypatch.setattr(conv, "_SETTLE_SECONDS", 0)


# Fakes


class FakeStore:
    """The project's folder in the bucket. `hooks[(name, n)]` answers the n-th read of `name` instead of the file;
    `modifiedAt` lists the answers of the project's modifiedAt reads (an exception is raised)."""

    def __init__(self, files: dict[str, bytes]):
        self.files = dict(files)
        self.log: list[tuple] = []
        self.hooks: dict = {}
        self.refuse: set[str] = set()
        self.modifiedAt: list = ["2026-11-10T08:00:00+00:00"]

    def read(self, name: str) -> bytes:
        self.log.append(("read", name))
        count = sum(1 for entry in self.log if entry == ("read", name))
        hook = self.hooks.get((name, count))
        if hook is not None:
            return hook()
        if name not in self.files:
            raise FileNotFoundError(name)
        return self.files[name]

    def write(self, name: str, data: bytes, overwrite: bool) -> None:
        self.log.append(("write", name, overwrite))
        if name in self.refuse:
            raise RuntimeError("upload refused")
        if not overwrite and name in self.files:
            raise RuntimeError("already exists")
        self.files[name] = bytes(data)

    def projectModifiedAt(self):
        self.log.append(("modifiedAt",))
        value = self.modifiedAt[0] if len(self.modifiedAt) == 1 else self.modifiedAt.pop(0)
        if isinstance(value, Exception):
            raise value
        return value

    def writes(self) -> list:
        return [entry for entry in self.log if entry[0] == "write"]


def _bar(labels, values, datasetLabel="Total Revenue", xLabels="Region", yLabels="Total Revenue", title="t", chartType="bar"):
    return {"chartType": chartType, "title": title, "xLabels": xLabels, "yLabels": yLabels,
            "data": {"labels": list(labels), "datasets": [{"label": datasetLabel, "data": list(values)}]}}


def _sql(name):
    return f"SELECT region, SUM(revenue) AS revenue FROM orders WHERE tag = '{name}' GROUP BY region ORDER BY region"


def _request(name, chartType="bar", title="Model title", sql=None):
    encoding = {"x": "region", "y": ["revenue"]} if chartType != "card" else {"value": "n", "label": "Orders"}
    return ChartRequest.model_validate({"chartType": chartType, "title": title, "sql": sql or _sql(name), "encoding": encoding})


def _widget(widgetId, chart, code=None, query=None, **extra):
    widget = {"id": widgetId, "chartType": chart.get("chartType"), "title": chart.get("title"), "label": chart.get("label"),
              "xLabels": chart.get("xLabels"), "yLabels": chart.get("yLabels"), "data": chart.get("data")}
    if "map" in chart:
        widget["map"] = chart["map"]
    if query is not None:
        widget["query"] = query
    widget.update(layout={"x": 0, "y": 0, "w": 6, "h": 10}, generatedCode=_python(chart.get("title")) if code is None else code, **extra)
    return widget


def _config(*widgets, page="page-1", more=None):
    config = {page: {"name": "Sales", "isAutomatic": True, "widgets": list(widgets)}}
    config.update(more or {})
    return config


def _bytes(config) -> bytes:
    return json.dumps(config, indent=4).encode("utf-8")


def _store(config):
    return FakeStore({CONFIG: _bytes(config), "metadata.json": json.dumps(METADATA).encode("utf-8")})


def _rowsOf(chart):
    """The query result a chart was built from: region and revenue for a category chart, one value for a card."""
    if chart.get("chartType") == "card":
        return [{"n": chart["data"]}]
    data = chart.get("data")
    if isinstance(data, dict) and "labels" in data:
        return [{"region": label, "revenue": value} for label, value in zip(data["labels"], data["datasets"][0]["data"])]
    return []


def _visible(widget):
    return {key: copy.deepcopy(widget[key]) for key in CHART_KEYS if key in widget}


class _Fakes:
    """The workflow, the runs and the filtered re-runs.

    - `plans[prompt]`: what the workflow makes of a description: a ChartRequest, `(stage, response)` for a failure
      the workflow logged, a response dict, or an exception.
    - `charts[sql]`: what the refresh-style run returns (a chart or an exception); `finals[sql]` what the workflow's
      own run returned (default: the same chart); `rows[sql]` and `truncated[sql]` the query result behind it.
    - `filterSets`: the filter sets the spot check uses; `filtered(form, widget, filters)` what a filtered re-run of
      the saved Python ("python") or of the request ("sql") shows: a chart, or None for a failed run. By default both
      show the saved chart. A form that still fails after the retry is diagnosed as deterministic (`_whyRerunFailed`).
    - `served(form, phase)`: the table names a fake child asks the parent for during the unfiltered render ("render",
      form "sql") or a filtered re-run ("rerun"). They go through the real `utils.sandboxRunner.serveTables` (as the
      module global, so a hook on it sees them), with `spool_table` writing empty files under `folder`.
    """

    def __init__(self, monkeypatch, plans=None, charts=None, finals=None, rows=None, truncated=None, filterSets=None, filtered=None,
                 served=None, folder=None):
        self.plans = plans or {}
        self.charts = charts or {}
        self.finals = finals or {}
        self.rows = rows or {}
        self.truncated = truncated or {}
        self.filterSets = [[{"orders.region": "East"}]] if filterSets is None else filterSets
        self.filtered = filtered or (lambda form, widget, filters: _visible(widget))
        self.served = served
        self.folder = folder
        self.prompts: list[str] = []
        self.renders: list[dict] = []
        self.reruns: list[tuple] = []
        self.rerunTables: list = []
        self.metadatas: list[dict] = []
        self.configs: list = []
        fakes = self

        class Engine:
            def __init__(self, replay):
                self.failure = None
                self.replay = replay

            def invoke(self, metadata, prompt, project):
                fakes.prompts.append(prompt)
                fakes.metadatas.append(metadata)
                self.failure = None
                plan = fakes.plans[prompt]
                if isinstance(plan, Exception):
                    raise plan
                if isinstance(plan, ChartRequest):
                    chart = fakes.finals.get(plan.sql, fakes.charts.get(plan.sql))
                    output = copy.deepcopy(chart) if isinstance(chart, dict) else {"chartType": plan.chartType}
                    output["title"] = plan.title
                    return {"finalOutput": output, "generatedCode": encodeGeneratedCode(plan)}
                if isinstance(plan, tuple):
                    stage, response = plan
                    self.failure = {"stage": stage, "error": "detail", "repairs": 2}
                    return response
                return plan

        def serve(form, phase):
            if fakes.served is not None:
                names = fakes.served(form, phase)
                requests = io.BytesIO(b"".join(json.dumps(name).encode("utf-8") + b"\n" for name in names))
                sandboxRunner.serveTables(PROJECT, requests, io.BytesIO(), str(fakes.folder), threading.Event())

        def render(manager, projectId, request, rerunTables):
            fakes.renders.append({"sql": request.sql, "title": request.title, "rerunTables": rerunTables, "projectId": projectId})
            serve("sql", "render")
            chart = fakes.charts[request.sql]
            if isinstance(chart, Exception):
                raise chart
            table = pa.Table.from_pylist(fakes.rows.get(request.sql, _rowsOf(chart)))
            return {**copy.deepcopy(chart), "title": request.title}, table, fakes.truncated.get(request.sql, False)

        def rerun(widget, filters, projectId, rerunTables):
            form = "sql" if decodeGeneratedCode(widget.get("generatedCode")) is not None else "python"
            fakes.reruns.append((form, widget.get("id"), json.dumps(filters)))
            fakes.rerunTables.append(rerunTables)
            serve(form, "rerun")
            shown = fakes.filtered(form, widget, filters)
            if shown is None:
                return copy.deepcopy(widget), None
            fresh = {**copy.deepcopy(widget), **shown}
            return fresh, shown

        monkeypatch.setattr(conv, "_Engine", Engine)
        monkeypatch.setattr(conv, "_renderWithResult", render)
        monkeypatch.setattr(conv, "_filterSets", lambda job, pageId, widget, request: copy.deepcopy(fakes.filterSets))
        monkeypatch.setattr(conv, "_rerunUnderFilter", rerun)
        monkeypatch.setattr(conv, "_utcNow", lambda: NOW)
        monkeypatch.setattr(conv, "_schemasOf", lambda job, tables: {"orders": FAKE_ORDERS})
        if served is not None:
            monkeypatch.setattr(sandboxRunner, "spool_table", _emptySpool)
        # Why a form failed under a filter: never a real run in these tests.
        monkeypatch.setattr(conv, "_whyRerunFailed", lambda job, form, widget, request, filters: {"cause": "error key", "transient": False},
                            raising=False)


def _emptySpool(projectId, tableName, path, runEnded):
    """A table spooled as an empty file: what the parent hands over does not matter to these tests."""
    Path(path).write_bytes(b"")
    return path


def _run(tmp_path, store, *extra):
    # Every write here is made with the rollback rule accepted; the tests of the flag itself call `main` directly.
    accepted = ["--accept-rollback-rule"] if "--write" in extra else []
    return conv.main(["--project", PROJECT, "--out", str(tmp_path / "report.json"), *extra, *accepted], store=store)


def _report(tmp_path):
    return json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))


def _verdicts(report):
    return {entry["widgetId"]: entry["verdict"] for entry in report["widgets"]}


def _entries(tmp_path):
    return {entry["widgetId"]: entry for entry in _report(tmp_path)["widgets"]}


def _stdout(capsys):
    return capsys.readouterr().out.splitlines()


SAVED = _bar(["East", "North"], [10.5, 20])
FAKE_ORDERS = pa.schema([("region", pa.string()), ("revenue", pa.float64()), ("tag", pa.string())])


# The brief's four


def test_dryRunWritesNothing(tmp_path, monkeypatch, capsys):
    fakes = _Fakes(monkeypatch, plans={"Revenue by region": _request("one")}, charts={_sql("one"): SAVED})
    config = _config(_widget("w1", SAVED, query="Revenue by region"))
    store = _store(config)
    before = dict(store.files)

    assert _run(tmp_path, store) == 0

    assert store.writes() == [] and store.files == before
    # A dry run never reads the project row either.
    assert ("modifiedAt",) not in store.log
    report = _report(tmp_path)
    assert report["mode"] == "dryRun" and report["backup"] is None and report["written"] == 0
    [entry] = report["widgets"]
    assert entry["verdict"] == "match" and entry["page"] == "page-1" and entry["widgetId"] == "w1"
    assert entry["filtersChecked"] == 1
    # The report carries the request a write would store, with the saved title.
    assert entry["chartRequest"]["title"] == "t" and decodeGeneratedCode(entry["generatedCode"]).sql == _sql("one")
    assert report["counts"] == {"widgets": 1, "candidates": 1, "match": 1, "differ": 0, "failed": 0, "skipped": 0, "filtersChecked": 1}
    assert _stdout(capsys) == ["widgets 1", "candidates 1", "match 1", "differ 0", "failed 0", "skipped 0",
                               "filters 1", "written 0", "backup none"]
    # The Python and the request both re-ran under the filter, once each.
    assert [(form, widgetId) for form, widgetId, _ in fakes.reruns] == [("python", "w1"), ("sql", "w1")]


def test_onlyExactMatchesAreReplaced(tmp_path, monkeypatch, capsys):
    charts = {
        "exact": SAVED,
        "close": _bar(["East", "North"], [10.5 * (1 + 1e-12), 20]),
        "value": _bar(["East", "North"], [10.5, 21]),
        "order": _bar(["North", "East"], [20, 10.5]),
        "legend": _bar(["East", "North"], [10.5, 20], datasetLabel="Revenue"),
        "axis": _bar(["East", "North"], [10.5, 20], xLabels="Sales Region"),
    }
    plans = {f"q-{name}": _request(name) for name in charts}
    plans["q-fails"] = ("check", {"finalOutput": {"error": "The query names an unknown table."}, "generatedCode": "{}"})
    plans["q-busy-run"] = _request("busy")
    sqlCharts = {_sql(name): chart for name, chart in charts.items()}
    sqlCharts[_sql("busy")] = SandboxBusyError(BUSY_MESSAGE)
    _Fakes(monkeypatch, plans=plans, charts=sqlCharts)
    widgets = [_widget(f"w-{prompt[2:]}", SAVED, query=prompt) for prompt in plans]
    config = _config(*widgets, more={"page-2": {"name": "Other", "widgets": [_widget("w-panel", SAVED, code=PANEL)]}})
    store = _store(config)

    assert _run(tmp_path, store, "--write") == 0

    report = _report(tmp_path)
    assert _verdicts(report) == {
        "w-exact": "match", "w-close": "match", "w-value": "differ", "w-order": "differ", "w-legend": "differ",
        "w-axis": "differ", "w-fails": "failed", "w-busy-run": "failed", "w-panel": "skipped",
    }
    fields = {entry["widgetId"]: entry.get("field") for entry in report["widgets"] if entry["verdict"] == "differ"}
    assert fields == {"w-value": "data.datasets[0].data[1]", "w-order": "data.labels[0]",
                      "w-legend": "data.datasets[0].label", "w-axis": "xLabels"}
    stages = {entry["widgetId"]: (entry["step"], entry["stage"]) for entry in report["widgets"] if entry["verdict"] == "failed"}
    assert stages == {"w-fails": ("generate", "check"), "w-busy-run": ("render", "busy")}
    # A failed or differing widget carries no request for review to mistake for a conversion.
    assert all("generatedCode" not in entry for entry in report["widgets"] if entry["verdict"] != "match")

    after = json.loads(store.files[CONFIG])
    changed = _changedGeneratedCode(config, after)
    assert changed == {"w-exact", "w-close"}
    for page in after.values():
        for widget in page["widgets"]:
            if widget["id"] in changed:
                request = decodeGeneratedCode(widget["generatedCode"])
                assert request.sql == _sql(widget["id"][2:]) and request.title == "t"
    # The service's own JSON settings.
    assert store.files[CONFIG] == json.dumps(after, indent=4).encode("utf-8")
    assert report["written"] == 2 and report["backup"] == BACKUP
    assert _stdout(capsys)[-2:] == ["written 2", f"backup {BACKUP}"]


def test_backupBeforeWrite(tmp_path, monkeypatch):
    _Fakes(monkeypatch, plans={"q": _request("one")}, charts={_sql("one"): SAVED})
    store = _store(_config(_widget("w1", SAVED, query="q")))
    original = store.files[CONFIG]

    assert _run(tmp_path, store, "--write") == 0

    steps = [entry for entry in store.log if entry != ("read", "metadata.json")]
    assert steps == [
        ("modifiedAt",),
        ("read", CONFIG),
        ("write", BACKUP, False),
        ("read", BACKUP),
        ("read", CONFIG),
        ("write", CONFIG, True),
        ("read", CONFIG),
        ("modifiedAt",),
        ("read", CONFIG),
    ]
    assert store.files[BACKUP] == original and store.files[CONFIG] != original
    report = _report(tmp_path)
    assert report["outcome"] == "written" and report["modifiedAtCheck"] == "unchanged" and report["liveAfterWrite"] == "asWritten"


def test_panelAndFailureWidgetsAreSkipped(tmp_path, monkeypatch):
    request = _request("one")
    fakes = _Fakes(monkeypatch, plans={"q": request}, charts={_sql("one"): SAVED})
    with open(Path(conv.__file__).resolve().parent.parent / "codeTemplates.yaml", encoding="utf-8") as handle:
        import yaml

        templates = yaml.safe_load(handle)
    from api.services.reportingService import ReportingService

    template = ReportingService._savedPanelCode(SimpleNamespace(codeTemplates=templates), "panelChartWithoutBlend", dict(
        projectId=PROJECT, chartType="bar", xAxis="region", yAxis="revenue", aggregationMetric="sum",
        dataSourceName="orders", tablesUsed="orders", index=None, columns=None, values=None, selectedColumns=None,
        mapType=None, isFilterApplied=False, filters=None, geoCodeColumn=None,
    ))
    failedCard = {"chartType": "card", "title": "Chart: q", "label": "Status", "xLabels": "Status", "yLabels": "Value", "data": "Error/No data"}
    widgets = [
        _widget("w-template", SAVED, code=template),
        _widget("w-panel", SAVED, code=PANEL),
        # Code that no longer parses still names the template it came from: the regex fallback.
        _widget("w-panel-broken", SAVED, code="def panelChart(projectId,\n    chartType\nprint(("),
        _widget("w-failed", failedCard, code="# Failed to generate code for: q\n# Error: boom"),
        _widget("w-failed-indented", failedCard, code="\n  # Failed to generate code for: q"),
        _widget("w-empty", SAVED, code="   "),
        _widget("w-none", SAVED, code=None, generatedCodeNone=True),
        _widget("w-request", SAVED, code=encodeGeneratedCode(request)),
        _widget("w-bad-version", SAVED, code='{"nubrixChart": 9, "chartType": "bar"}'),
        "not a widget",
        _widget("w-python", SAVED, query="q"),
    ]
    widgets[6]["generatedCode"] = None
    del widgets[6]["generatedCodeNone"]
    store = _store(_config(*widgets))
    assert _run(tmp_path, store, "--write") == 0

    report = _report(tmp_path)
    reasons = {entry["widgetId"]: entry.get("reason") for entry in report["widgets"] if entry["verdict"] == "skipped"}
    assert reasons == {
        "w-template": "panelChart", "w-panel": "panelChart", "w-panel-broken": "panelChart", "w-failed": "failedCard",
        "w-failed-indented": "failedCard", "w-empty": "emptyCode", "w-none": "emptyCode", "w-request": "chartRequest",
        "w-bad-version": "chartRequest", None: "notAWidget",
    }
    assert _verdicts(report)["w-python"] == "match"
    # Only the Python widget went to the model.
    assert fakes.prompts == ["q"]
    assert report["counts"]["skipped"] == 10 and report["counts"]["candidates"] == 1
    after = json.loads(store.files[CONFIG])
    assert _changedGeneratedCode(_config(*widgets), after) == {"w-python"}


# The write: only the matches' generatedCode changes, and every abort leaves the live config alone


def _changedGeneratedCode(before: dict, after: dict) -> set:
    """The ids of the widgets whose generatedCode differs; fails if anything else in the config differs."""
    assert list(before) == list(after)
    changed = set()
    for pageId in before:
        pageBefore, pageAfter = before[pageId], after[pageId]
        assert {k: v for k, v in pageBefore.items() if k != "widgets"} == {k: v for k, v in pageAfter.items() if k != "widgets"}
        assert len(pageBefore.get("widgets", [])) == len(pageAfter.get("widgets", []))
        for old, new in zip(pageBefore.get("widgets", []), pageAfter.get("widgets", [])):
            if not isinstance(old, dict):
                assert old == new
                continue
            assert list(old) == list(new)
            assert {k: v for k, v in old.items() if k != "generatedCode"} == {k: v for k, v in new.items() if k != "generatedCode"}
            if old.get("generatedCode") != new.get("generatedCode"):
                changed.add(old["id"])
    return changed


def test_theWriteChangesOnlyTheMatchedGeneratedCode(tmp_path, monkeypatch):
    _Fakes(monkeypatch, plans={"q": _request("one"), "other": _request("two")},
           charts={_sql("one"): SAVED, _sql("two"): _bar(["x"], [1])})
    # Keys the service never writes, unicode, a float that only repr keeps, and a page without widgets all survive.
    config = _config(
        _widget("w1", SAVED, query="q", extraKey={"nested": [1, 2.000000000000001, None, True]}),
        _widget("w2", SAVED, query="other"),
        more={"page-2": {"name": "Über café", "widgets": []}, "page-3": {"name": "No widgets"}},
    )
    store = _store(config)
    assert _run(tmp_path, store, "--write") == 0
    after = json.loads(store.files[CONFIG])
    assert _changedGeneratedCode(config, after) == {"w1"}
    expected = copy.deepcopy(config)
    expected["page-1"]["widgets"][0]["generatedCode"] = after["page-1"]["widgets"][0]["generatedCode"]
    assert store.files[CONFIG] == json.dumps(expected, indent=4).encode("utf-8")


def test_aConcurrentEditAbortsWithoutWriting(tmp_path, monkeypatch, capsys):
    _Fakes(monkeypatch, plans={"q": _request("one")}, charts={_sql("one"): SAVED})
    store = _store(_config(_widget("w1", SAVED, query="q")))
    original = store.files[CONFIG]
    moved = _widget("w1", SAVED, query="q")
    moved["layout"] = {"x": 6, "y": 0, "w": 6, "h": 10}
    edited = _bytes(_config(moved))
    store.hooks[(CONFIG, 2)] = lambda: edited

    assert _run(tmp_path, store, "--write") == 1

    assert ("write", CONFIG, True) not in store.log and store.files[CONFIG] == original
    report = _report(tmp_path)
    assert report["outcome"] == "aborted" and report["abortReason"] == "concurrentEdit" and report["written"] == 0
    # The backup was verified before the check, so it is named, and it holds the original.
    assert report["backup"] == BACKUP and store.files[BACKUP] == original
    out = capsys.readouterr()
    assert out.out.splitlines()[-2:] == ["written 0", f"backup {BACKUP}"]
    assert "concurrent" in out.err


def test_aDashboardSaveInProgressAbortsWithoutWriting(tmp_path, monkeypatch):
    """The check and the write hold the service's dashboard lock; a lock held past the wait stops the job before them."""
    from utils import dashboardLock

    _Fakes(monkeypatch, plans={"q": _request("one")}, charts={_sql("one"): SAVED})
    store = _store(_config(_widget("w1", SAVED, query="q")))
    original = store.files[CONFIG]
    monkeypatch.setattr(dashboardLock, "WAIT_SECONDS", 0.1)

    with dashboardLock.dashboardConfigLock(PROJECT):
        assert _run(tmp_path, store, "--write") == 1

    assert ("write", CONFIG, True) not in store.log and store.files[CONFIG] == original
    assert _report(tmp_path)["abortReason"] == "dashboardLocked"


def test_theWriteTakesTheDashboardLockWithRedisSwitchedBackOn(tmp_path, monkeypatch):
    """Redis is cut off while widgets are checked; the lock lives in Redis, so it must be taken after that ends."""
    import redis.connection
    from utils import dashboardLock

    connect = redis.connection.AbstractConnection.connect
    reachable = []

    class Client:
        def lock(self, name, **kwargs):
            class Lock:
                def acquire(self):
                    reachable.append(redis.connection.AbstractConnection.connect is connect)
                    return True

                def release(self):
                    pass

            return Lock()

    _Fakes(monkeypatch, plans={"q": _request("one")}, charts={_sql("one"): SAVED})
    store = _store(_config(_widget("w1", SAVED, query="q")))
    monkeypatch.setattr(dashboardLock, "_client", Client())

    assert _run(tmp_path, store, "--write") == 0
    assert reachable == [True]
    assert _report(tmp_path)["outcome"] == "written"


def test_aConfigThatCannotBeReadAgainAborts(tmp_path, monkeypatch):
    _Fakes(monkeypatch, plans={"q": _request("one")}, charts={_sql("one"): SAVED})
    store = _store(_config(_widget("w1", SAVED, query="q")))
    original = store.files[CONFIG]

    def gone():
        raise RuntimeError("storage down")

    store.hooks[(CONFIG, 2)] = gone
    assert _run(tmp_path, store, "--write") == 1
    assert ("write", CONFIG, True) not in store.log and store.files[CONFIG] == original
    assert _report(tmp_path)["abortReason"] == "concurrentEdit"


@pytest.mark.parametrize("failure", ["upload", "readBack", "mismatch"])
def test_aBackupThatCannotBeVerifiedAborts(tmp_path, monkeypatch, capsys, failure):
    _Fakes(monkeypatch, plans={"q": _request("one")}, charts={_sql("one"): SAVED})
    store = _store(_config(_widget("w1", SAVED, query="q")))
    original = store.files[CONFIG]
    if failure == "upload":
        store.refuse.add(BACKUP)
    elif failure == "readBack":
        def broken():
            raise RuntimeError("not found")

        store.hooks[(BACKUP, 1)] = broken
    else:
        store.hooks[(BACKUP, 1)] = lambda: original + b" "

    assert _run(tmp_path, store, "--write") == 1

    assert ("write", CONFIG, True) not in store.log and store.files[CONFIG] == original
    # The live config was never read again: nothing goes on after a failed backup.
    assert store.log.count(("read", CONFIG)) == 1
    report = _report(tmp_path)
    assert report["outcome"] == "aborted" and report["abortReason"] == "backupNotVerified" and report["written"] == 0
    # An unverified backup is never named as the backup: it may not exist, or belong to another run.
    assert report["backup"] is None and report["backupAttempted"] == BACKUP
    assert _stdout(capsys)[-1] == "backup none"


@pytest.mark.parametrize("failure,live,outcome,written", [
    ("upload", "original", "writeNotApplied", 0),
    ("readBack", "new", "writeLanded", 1),
    ("mismatch", "other", "changedBySomeoneElse", 0),
    ("mismatch", "unreadable", "unreadable", 0),
])
def test_aWriteThatCannotBeVerifiedIsClassifiedAndNeverRestored(tmp_path, monkeypatch, capsys, failure, live, outcome, written):
    _Fakes(monkeypatch, plans={"q": _request("one")}, charts={_sql("one"): SAVED})
    store = _store(_config(_widget("w1", SAVED, query="q")))
    original = store.files[CONFIG]
    if failure == "upload":
        store.refuse.add(CONFIG)
    elif failure == "readBack":
        def broken():
            raise RuntimeError("read timed out")

        store.hooks[(CONFIG, 3)] = broken
    else:
        store.hooks[(CONFIG, 3)] = lambda: b"{}"
    # The one classifying re-read after the failure.
    readNumber = 3 if failure == "upload" else 4
    if live == "other":
        store.hooks[(CONFIG, readNumber)] = lambda: b'{"edited": true}'
    elif live == "unreadable":
        def down():
            raise RuntimeError("down")

        store.hooks[(CONFIG, readNumber)] = down

    assert _run(tmp_path, store, "--write") == 1

    report = _report(tmp_path)
    assert report["outcome"] == "aborted" and report["abortReason"] == "writeNotVerified"
    assert report["writeOutcome"] == outcome and report["written"] == written
    assert report["backup"] == BACKUP and store.files[BACKUP] == original
    # No restore: the config is written at most once, and the backup is never copied back.
    assert [entry for entry in store.writes() if entry[1] == CONFIG] == [("write", CONFIG, True)]
    assert store.log.count(("read", CONFIG)) == readNumber
    out = capsys.readouterr()
    assert out.out.splitlines()[-1] == f"backup {BACKUP}"
    assert outcome in out.err and BACKUP in out.err


def test_theProjectChangingDuringTheJobIsReported(tmp_path, monkeypatch, capsys):
    _Fakes(monkeypatch, plans={"q": _request("one")}, charts={_sql("one"): SAVED})
    store = _store(_config(_widget("w1", SAVED, query="q")))
    store.modifiedAt = ["2026-11-10T08:00:00+00:00", "2026-11-11T09:00:01+00:00"]

    assert _run(tmp_path, store, "--write") == 1

    report = _report(tmp_path)
    assert report["outcome"] == "written" and report["abortReason"] == "possibleConcurrentEdit"
    assert report["modifiedAtCheck"] == "changed" and report["written"] == 1 and report["backup"] == BACKUP
    out = capsys.readouterr()
    assert out.out.splitlines()[-1] == f"backup {BACKUP}" and "possibleConcurrentEdit" in out.err and BACKUP in out.err


def _savedOverAfterTheWrite(tmp_path, monkeypatch, lastRead):
    _Fakes(monkeypatch, plans={"q": _request("one")}, charts={_sql("one"): SAVED})
    store = _store(_config(_widget("w1", SAVED, query="q")))
    original = store.files[CONFIG]
    # Reads of the config: the job's first, the check before the write, the read back, and the last look.
    store.hooks[(CONFIG, 4)] = lambda: lastRead(original)
    return store, _run(tmp_path, store, "--write")


def test_aSaveThatLandsOverTheNewConfigIsReported(tmp_path, monkeypatch, capsys):
    """A refresh does not touch `modifiedAt`. One that re-read the config just before the job wrote saves its copy
    over the new config a moment later, which undoes every conversion while the write itself was verified."""
    store, code = _savedOverAfterTheWrite(tmp_path, monkeypatch, lambda original: original)

    assert code == 1
    report = _report(tmp_path)
    assert (report["outcome"], report["abortReason"], report["liveAfterWrite"]) == ("written", "changedAfterWrite", "changed")
    assert report["modifiedAtCheck"] == "unchanged" and report["backup"] == BACKUP
    # Nothing is written again and nothing is restored.
    assert [entry for entry in store.writes() if entry[1] == CONFIG] == [("write", CONFIG, True)]
    out = capsys.readouterr()
    assert "changedAfterWrite" in out.err and BACKUP in out.err and "run the job again" in out.err


def test_aLastReadThatFailsIsReportedToo(tmp_path, monkeypatch, capsys):
    def gone(original):
        raise RuntimeError("storage down")

    _, code = _savedOverAfterTheWrite(tmp_path, monkeypatch, gone)

    assert code == 1
    report = _report(tmp_path)
    assert (report["abortReason"], report["liveAfterWrite"]) == ("changedAfterWrite", "unreadable")
    assert "unreadable" in capsys.readouterr().err


def test_theLastReadWaitsForASaveInFlight(tmp_path, monkeypatch):
    _Fakes(monkeypatch, plans={"q": _request("one")}, charts={_sql("one"): SAVED})
    store = _store(_config(_widget("w1", SAVED, query="q")))
    monkeypatch.setattr(conv, "_SETTLE_SECONDS", 7)
    monkeypatch.setattr(conv.time, "sleep", lambda seconds: store.log.append(("wait", seconds)))

    assert _run(tmp_path, store, "--write") == 0

    assert store.log[-3:] == [("modifiedAt",), ("wait", 7), ("read", CONFIG)]


def test_aChangedProjectIsStillNamedWhenTheConfigIsAsWritten(tmp_path, monkeypatch):
    _Fakes(monkeypatch, plans={"q": _request("one")}, charts={_sql("one"): SAVED})
    store = _store(_config(_widget("w1", SAVED, query="q")))
    store.modifiedAt = ["2026-11-10T08:00:00+00:00", "2026-11-11T09:00:01+00:00"]

    assert _run(tmp_path, store, "--write") == 1

    report = _report(tmp_path)
    assert (report["abortReason"], report["liveAfterWrite"]) == ("possibleConcurrentEdit", "asWritten")


def test_aDryRunTakesNoLastLook(tmp_path, monkeypatch):
    _Fakes(monkeypatch, plans={"q": _request("one")}, charts={_sql("one"): SAVED})
    store = _store(_config(_widget("w1", SAVED, query="q")))
    monkeypatch.setattr(conv.time, "sleep", lambda seconds: (_ for _ in ()).throw(AssertionError("waited")))

    assert _run(tmp_path, store) == 0

    assert store.log.count(("read", CONFIG)) == 1 and "liveAfterWrite" not in _report(tmp_path)


def test_aProjectRowThatCannotBeReadAbortsBeforeAnything(tmp_path, monkeypatch):
    fakes = _Fakes(monkeypatch, plans={"q": _request("one")}, charts={_sql("one"): SAVED})
    store = _store(_config(_widget("w1", SAVED, query="q")))
    store.modifiedAt = [RuntimeError("database down")]
    assert _run(tmp_path, store, "--write") == 1
    assert store.log == [("modifiedAt",)] and fakes.prompts == []
    assert _report(tmp_path)["abortReason"] == "modifiedAtUnreadable"


def test_nothingIsWrittenWhenNothingMatched(tmp_path, monkeypatch, capsys):
    _Fakes(monkeypatch, plans={"q": _request("one")}, charts={_sql("one"): _bar(["x"], [1])})
    store = _store(_config(_widget("w1", SAVED, query="q")))
    assert _run(tmp_path, store, "--write") == 0
    assert store.writes() == []
    report = _report(tmp_path)
    assert report["outcome"] == "nothingToWrite" and report["backup"] is None
    assert _stdout(capsys)[-2:] == ["written 0", "backup none"]


def test_aConfigThatCannotBeReadAtTheStartExitsOneAndWritesNothing(tmp_path, monkeypatch, capsys):
    _Fakes(monkeypatch)
    store = FakeStore({"metadata.json": b"{}"})
    assert _run(tmp_path, store, "--write") == 1
    assert store.writes() == []
    assert _report(tmp_path)["abortReason"] == "configUnreadable"


def test_anUnexpectedErrorAbortsWithItsClassAndWritesNothing(tmp_path, monkeypatch, capsys):
    _Fakes(monkeypatch, plans={"q": _request("one")}, charts={_sql("one"): SAVED})
    store = _store(_config(_widget("w1", SAVED, query="q")))
    store.files["metadata.json"] = b"not json"
    assert _run(tmp_path, store, "--write") == 1
    assert store.writes() == []
    report = _report(tmp_path)
    assert report["outcome"] == "aborted" and report["abortReason"] == "error:JSONDecodeError" and report["abortDetail"]
    out = capsys.readouterr()
    assert out.out.splitlines()[-1] == "backup none" and "was not changed" in out.err


# Generation


def test_theStoredQueryIsTheDescriptionElseTheCode(tmp_path, monkeypatch):
    code = _python("t")
    fakes = _Fakes(monkeypatch, plans={"Revenue by region": _request("one"), code: _request("one")}, charts={_sql("one"): SAVED})
    store = _store(_config(_widget("w1", SAVED, query="Revenue by region"), _widget("w2", SAVED), _widget("w3", SAVED, query="  ")))
    assert _run(tmp_path, store) == 0
    assert fakes.prompts == ["Revenue by region", code, code]
    # The run is against the tables a refresh of a saved chart request reads (here only the one active table).
    assert fakes.renders[0]["rerunTables"] == ("orders",) and fakes.renders[0]["projectId"] == PROJECT


def test_aDoubtAFailureAndAnExceptionAreReportedPerWidget(tmp_path, monkeypatch):
    plans = {
        "doubt": {"finalOutput": {"response": "Which period?"}, "rephrasedQuery": {"doubt": "Which period?"}},
        "timeout": ("timeout", {"finalOutput": {"error": "Execution timed out after 35 seconds."}}),
        "busy": ("busy", {"finalOutput": {"error": BUSY_MESSAGE}}),
        "boom": RuntimeError("model unreachable"),
        "renderFails": _request("bad"),
        "renderBreaks": _request("broken"),
        "ok": _request("one"),
    }
    charts = {_sql("bad"): ChartFailure("timeout", "Execution timed out after 35 seconds."), _sql("broken"): OSError("disk"),
              _sql("one"): SAVED}
    _Fakes(monkeypatch, plans=plans, charts=charts)
    widgets = [_widget(name, SAVED, query=name) for name in plans]
    store = _store(_config(*widgets))
    assert _run(tmp_path, store, "--write") == 0
    entries = _entries(tmp_path)
    assert {name: (entry["verdict"], entry.get("step"), entry.get("stage")) for name, entry in entries.items()} == {
        "doubt": ("failed", "generate", "doubt"),
        "timeout": ("failed", "generate", "timeout"),
        "busy": ("failed", "generate", "busy"),
        "boom": ("failed", "generate", "exception"),
        "renderFails": ("failed", "render", "timeout"),
        "renderBreaks": ("failed", "render", "run"),
        "ok": ("match", None, None),
    }
    assert "RuntimeError" in entries["boom"]["detail"] and "OSError" in entries["renderBreaks"]["detail"]
    after = json.loads(store.files[CONFIG])
    assert _changedGeneratedCode(_config(*widgets), after) == {"ok"}


def test_aTitleThatCannotBeKeptDiffersBeforeAnyModelCall(tmp_path, monkeypatch):
    fakes = _Fakes(monkeypatch, plans={"q": _request("one")}, charts={_sql("one"): SAVED})
    widgets = [_widget("kept", SAVED, query="q"), _widget("none", SAVED, query="q"), _widget("long", SAVED, query="q"),
               _widget("dynamic", SAVED, query="q", code="title = f'Sales {year}'\nprint(title)")]
    widgets[1]["title"] = None
    widgets[2]["title"] = "x" * 201
    store = _store(_config(*widgets))
    assert _run(tmp_path, store) == 0
    entries = _entries(tmp_path)
    assert entries["kept"]["verdict"] == "match" and entries["kept"]["chartRequest"]["title"] == "t"
    # A refresh shows the request's title, so a title a request cannot hold, or one the Python builds at run time,
    # would change: no model call is spent on those.
    assert {name: (entries[name]["verdict"], entries[name]["field"]) for name in ("none", "long", "dynamic")} == {
        "none": ("differ", "title"), "long": ("differ", "title"), "dynamic": ("differ", "dynamicTitle"),
    }
    assert fakes.prompts == ["q"]


def test_pythonThatReadsTheClockDiffersBeforeAnyModelCall(tmp_path, monkeypatch):
    fakes = _Fakes(monkeypatch, plans={"q": _request("one")}, charts={_sql("one"): SAVED})
    clock = _python("t") + "\nimport datetime\nstart = datetime.date.today()"
    store = _store(_config(_widget("w1", SAVED, query="q", code=clock)))
    assert _run(tmp_path, store) == 0
    assert (_entries(tmp_path)["w1"]["verdict"], _entries(tmp_path)["w1"]["field"]) == ("differ", "relativeTime")
    assert fakes.prompts == []


def test_noCreditsAndNoLangfuseForTheWholeJob(tmp_path, monkeypatch):
    """A real model run gets no callbacks at all: no credit callback, and no Langfuse even with its keys set."""
    import utils.llm

    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-test-only")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-test-only")
    monkeypatch.setenv("LANGFUSE_HOST", "http://localhost:1")
    seen = {}

    class Workflow:
        def invoke(self, state, config=None):
            seen["config"] = config
            # Anything inside the job that asks for a Langfuse config gets none.
            seen["inside"] = utils.llm.getLangfuseConfig(trace_name="x", perRequestHandler=True)
            seen["handler"] = utils.llm.getLangfuseHandler()
            return {"finalOutput": {"response": "?"}}

    real = conv._Engine

    def engine(replay):
        built = real.__new__(real)
        built.engine, built.replay, built.failure, built.knownMetadata = "sql", replay, None, None
        from nubrix.workflows import sqlChartWorkflow

        built.module, built.workflow = sqlChartWorkflow, Workflow()
        return built

    _Fakes(monkeypatch)
    monkeypatch.setattr(conv, "_Engine", engine)
    for mode in ([], ["--write"]):
        seen.clear()
        assert _run(tmp_path, _store(_config(_widget("w1", SAVED, query="q"))), *mode) == 0
        assert seen == {"config": None, "inside": {}, "handler": None}
    assert utils.llm.newLangfuseHandler is not None and utils.llm.getLangfuseHandler.__name__ == "getLangfuseHandler"


# I1: a match must hold beyond one unfiltered run


def test_aMatchNeedsTheWorkflowsOwnRunToAgree(tmp_path, monkeypatch):
    _Fakes(monkeypatch, plans={"q": _request("one")}, charts={_sql("one"): SAVED},
           finals={_sql("one"): _bar(["North", "East"], [20, 10.5])})
    store = _store(_config(_widget("w1", SAVED, query="q")))
    assert _run(tmp_path, store, "--write") == 0
    entry = _entries(tmp_path)["w1"]
    assert (entry["verdict"], entry["field"]) == ("differ", "nondeterministic") and store.writes() == []


@pytest.mark.parametrize("sql,columns,keys", [
    ("SELECT region, SUM(revenue) AS total FROM orders GROUP BY region ORDER BY region", ["region", "total"], ["region"]),
    ("SELECT region, SUM(revenue) AS total FROM orders GROUP BY region ORDER BY total DESC, region", ["region", "total"], ["total", "region"]),
    ("SELECT region, SUM(revenue) AS total FROM orders GROUP BY region ORDER BY 2 DESC, 1", ["region", "total"], ["total", "region"]),
    ("SELECT o.region, SUM(o.revenue) AS total FROM orders AS o GROUP BY o.region ORDER BY SUM(o.revenue) DESC, o.region",
     ["region", "total"], ["total", "region"]),
    ("WITH t AS (SELECT region, revenue FROM orders) SELECT region, SUM(revenue) AS s FROM t GROUP BY region ORDER BY region",
     ["region", "s"], ["region"]),
    ("SELECT 'a' AS k, 1 AS v UNION ALL SELECT 'b', 2 ORDER BY k", ["k", "v"], ["k"]),
    ("SELECT region, SUM(revenue) AS total FROM orders GROUP BY region", ["region", "total"], None),
    ("SELECT region, total FROM (SELECT region, SUM(revenue) AS total FROM orders GROUP BY region ORDER BY region) AS s",
     ["region", "total"], None),
    ("SELECT region, SUM(revenue) AS total FROM orders GROUP BY region ORDER BY lower(region)", ["region", "total"], None),
    ("SELECT region, SUM(revenue) AS total FROM orders GROUP BY region ORDER BY 3", ["region", "total"], None),
    ("SELECT * FROM orders ORDER BY region", ["region", "revenue"], ["region"]),
])
def test_theOuterOrderByKeysAreOutputColumns(sql, columns, keys):
    assert conv.orderKeys(sql, columns) == keys


@pytest.mark.parametrize("sql,rows,reason", [
    # No outer ORDER BY.
    ("SELECT region, SUM(revenue) AS revenue FROM orders GROUP BY region",
     [{"region": "East", "revenue": 1.0}, {"region": "North", "revenue": 2.0}], "unstableOrder"),
    # Ties on the key: the order of the tied rows is not fixed.
    ("SELECT region, revenue FROM orders ORDER BY revenue",
     [{"region": "East", "revenue": 1.0}, {"region": "North", "revenue": 1.0}], "unstableOrder"),
    # One row today: a grouped query could return more on other data, so it needs the order too.
    ("SELECT region, SUM(revenue) AS revenue FROM orders GROUP BY region", [{"region": "East", "revenue": 1.0}], "unstableOrder"),
    ("SELECT region, revenue FROM orders ORDER BY revenue, region",
     [{"region": "East", "revenue": 1.0}, {"region": "North", "revenue": 1.0}], None),
])
def test_anUnstableOrderIsRefused(sql, rows, reason):
    request = _request("x", sql=sql)
    chart = _bar([row["region"] for row in rows], [row["revenue"] for row in rows])
    assert conv.resultRefusal(request, chart, pa.Table.from_pylist(rows), False) == reason


@pytest.mark.parametrize("sql,reason", [
    ("SELECT region, SUM(revenue) AS s FROM orders GROUP BY region ORDER BY s DESC LIMIT 50", "truncated"),
    ("WITH top_x AS (SELECT region FROM orders GROUP BY region ORDER BY SUM(revenue) DESC LIMIT 5) "
     "SELECT region, SUM(revenue) AS s FROM orders WHERE region IN (SELECT region FROM top_x) GROUP BY region ORDER BY region", "truncated"),
    ("SELECT CASE WHEN rn <= 9 THEN region ELSE 'Other' END AS label, SUM(s) AS s FROM r GROUP BY ALL ORDER BY label", "truncated"),
    ("SELECT region, revenue FROM orders QUALIFY row_number() OVER (PARTITION BY region ORDER BY revenue) = 1 ORDER BY region", "truncated"),
    ("SELECT region, rank() OVER (ORDER BY revenue) AS r FROM orders ORDER BY r, region", "nondeterministic"),
    ("SELECT region, revenue FROM orders USING SAMPLE 10 ORDER BY region", "truncated"),
    ("SELECT region, revenue FROM orders ORDER BY region OFFSET 2", "truncated"),
    ("SELECT region FROM orders WHERE order_date >= CURRENT_DATE - 29 ORDER BY region", "relativeTime"),
    ("SELECT region FROM orders WHERE order_date >= current_date ORDER BY region", "relativeTime"),
    ("SELECT region FROM orders WHERE order_date < now() ORDER BY region", "relativeTime"),
    ("SELECT region FROM orders WHERE order_date < today() ORDER BY region", "relativeTime"),
    ("SELECT region FROM orders WHERE order_date < CURRENT_TIMESTAMP ORDER BY region", "relativeTime"),
    ("SELECT region FROM orders WHERE order_date >= get_current_timestamp() ORDER BY region", "relativeTime"),
    ("SELECT region FROM orders WHERE order_date >= (SELECT max(order_date) FROM orders) - INTERVAL 30 DAY ORDER BY region", "relativeTime"),
    ("SELECT region, random() AS r FROM orders ORDER BY region", "nondeterministic"),
    ("SELECT string_agg(region, ', ') AS regions FROM orders", "nondeterministic"),
    ("SELECT any_value(region) AS region FROM orders", "nondeterministic"),
    ("SELECT region, SUM(revenue) AS s FROM orders WHERE region <> 'other place' GROUP BY region ORDER BY region", None),
    ("SELECT \"now\", \"today\" FROM orders ORDER BY \"now\"", None),
    ("SELECT region, order_date + INTERVAL 1 DAY AS d FROM orders WHERE order_date >= DATE '2025-01-01' ORDER BY region", None),
])
def test_sqlThatCutsMovesOrIsRandomIsRefused(sql, reason):
    assert conv.sqlRefusal(sql) == reason


def test_refusedSqlIsADifferWithoutARun(tmp_path, monkeypatch):
    limited = _request("one", sql=_sql("one") + " LIMIT 50")
    fakes = _Fakes(monkeypatch, plans={"q": limited}, charts={limited.sql: SAVED})
    store = _store(_config(_widget("w1", SAVED, query="q")))
    assert _run(tmp_path, store) == 0
    assert (_entries(tmp_path)["w1"]["verdict"], _entries(tmp_path)["w1"]["field"]) == ("differ", "truncated")
    assert fakes.renders == []


def _labels(count):
    return [f"L{index:04d}" for index in range(count)]


@pytest.mark.parametrize("case", ["launcherTruncated", "rowCap", "labelCap", "scatterDropped", "geoDropped"])
def test_aResultAtACapIsRefused(case):
    if case == "launcherTruncated":
        request, chart, rows, truncated = _request("x"), _bar(["a", "b"], [1, 2]), [{"region": "a", "revenue": 1}, {"region": "b", "revenue": 2}], True
    elif case == "rowCap":
        request = ChartRequest.model_validate({"chartType": "table", "title": "t", "encoding": {}, "sql": "SELECT region FROM orders ORDER BY region"})
        rows = [{"region": label} for label in _labels(1000)]
        chart, truncated = {"chartType": "table", "title": "t", "columns": ["region"], "data": rows}, False
    elif case == "labelCap":
        labels = _labels(LABEL_CAP)
        rows = [{"region": label, "revenue": 1} for label in labels]
        request, chart, truncated = _request("x"), _bar(labels, [1] * LABEL_CAP), False
    elif case == "scatterDropped":
        request = ChartRequest.model_validate({"chartType": "scatter", "title": "t", "encoding": {"x": "a", "y": "b"},
                                               "sql": "SELECT a, b FROM orders ORDER BY a"})
        rows = [{"a": 1.0, "b": 2.0}, {"a": 2.0, "b": None}]
        chart, truncated = {"chartType": "scatter", "title": "t", "data": {"datasets": [{"label": "B", "data": [{"x": 1.0, "y": 2.0}]}]}}, False
    else:
        request = ChartRequest.model_validate({"chartType": "geoMap", "title": "t", "encoding": {"lat": "lat", "long": "long"},
                                               "sql": "SELECT lat, long FROM stores ORDER BY lat"})
        rows = [{"lat": 1.0, "long": 2.0}, {"lat": 95.0, "long": 2.0}]
        chart, truncated = {"chartType": "geoMap", "title": "t", "map": {"mapType": "scatterMap", "data": {"points": [
            {"id": "0", "lat": 1.0, "long": 2.0, "label": "1.0, 2.0"}]}}}, False
    assert conv.resultRefusal(request, chart, pa.Table.from_pylist(rows), truncated) == "truncated"


def test_aRefusedResultIsADifferAndNothingIsWritten(tmp_path, monkeypatch):
    _Fakes(monkeypatch, plans={"q": _request("one")}, charts={_sql("one"): SAVED}, truncated={_sql("one"): True})
    store = _store(_config(_widget("w1", SAVED, query="q")))
    assert _run(tmp_path, store, "--write") == 0
    assert (_entries(tmp_path)["w1"]["verdict"], _entries(tmp_path)["w1"]["field"]) == ("differ", "truncated")
    assert store.writes() == []


# Round 2, R1: only aggregates and windows on the allow-list


@pytest.mark.parametrize("sql,reason", [
    # Each of these returns an arbitrary member of a tie.
    ("SELECT region, mode(product_id) AS m FROM orders GROUP BY region ORDER BY region", "nondeterministic"),
    ("SELECT region, arg_max(product_id, revenue) AS p FROM orders GROUP BY region ORDER BY region", "nondeterministic"),
    ("SELECT region, max_by(product_id, revenue) AS p FROM orders GROUP BY region ORDER BY region", "nondeterministic"),
    ("SELECT region, approx_top_k(product_id, 3) AS p FROM orders GROUP BY region ORDER BY region", "nondeterministic"),
    ("SELECT region, my_unknown_fn(revenue) AS p FROM orders GROUP BY region ORDER BY region", "nondeterministic"),
    # DuckDB's max(x, n) is a top-n list.
    ("SELECT region, max(revenue, 3) AS p FROM orders GROUP BY region ORDER BY region", "nondeterministic"),
    ("SELECT order_id, lag(revenue) OVER (ORDER BY order_id) AS p FROM orders ORDER BY order_id", "nondeterministic"),
    # A ranking over an order that can tie, and a row frame over one.
    ("SELECT region, row_number() OVER (PARTITION BY region ORDER BY revenue) AS n FROM orders ORDER BY region, n", "nondeterministic"),
    ("SELECT order_date, SUM(revenue) OVER (ORDER BY order_date ROWS BETWEEN 2 PRECEDING AND CURRENT ROW) AS s "
     "FROM orders ORDER BY order_date", "nondeterministic"),
    # A ranking used to cut is a top-N.
    ("WITH r AS (SELECT region, row_number() OVER (ORDER BY region) AS rn FROM orders GROUP BY region) "
     "SELECT region FROM r WHERE rn <= 2 ORDER BY region", "truncated"),
    # On the list.
    ("SELECT region, COUNT(*) AS n, COUNT(DISTINCT product_id) AS p, SUM(quantity) AS q, AVG(revenue) AS a, MIN(revenue) AS lo, "
     "MAX(revenue) AS hi, median(revenue) AS md, quantile_cont(revenue, 0.5) AS qc, quantile_disc(revenue, 0.5) AS qd, "
     "stddev(revenue) AS sd, stddev_pop(revenue) AS sp, var_samp(revenue) AS vs, var_pop(revenue) AS vp, "
     "bool_and(quantity > 1) AS ba, bool_or(quantity > 1) AS bo FROM orders GROUP BY region ORDER BY region", None),
    ("SELECT region, SUM(revenue) AS s, rank() OVER (ORDER BY SUM(revenue) DESC, region) AS r FROM orders GROUP BY region ORDER BY region", None),
    ("SELECT region, dense_rank() OVER (ORDER BY region) AS r FROM orders GROUP BY region ORDER BY region", None),
    ("SELECT date_part('year', order_date) AS y, COUNT(*) AS n FROM orders GROUP BY 1 ORDER BY 1", None),
    ("SELECT region, SUM(revenue) OVER (PARTITION BY region) AS s FROM orders GROUP BY region, revenue ORDER BY region, s", None),
])
def test_onlyAggregatesOnTheAllowListConvert(sql, reason):
    assert conv.sqlRefusal(sql) == reason


# Round 2, R2: the order must be unique by construction, not only in today's rows


def _keyed(sql, rows):
    """A request, its bar chart and its result, for rows whose first column is the label and second the value."""
    names = list(rows[0])
    chart = _bar([row[names[0]] for row in rows], [row[names[1]] for row in rows])
    return _request("x", sql=sql), chart, pa.Table.from_pylist(rows)


@pytest.mark.parametrize("sql,rows,reason", [
    # The totals are distinct today, and can tie tomorrow.
    ("SELECT region, SUM(revenue) AS total FROM orders GROUP BY region ORDER BY total DESC",
     [{"region": "East", "total": 2.0}, {"region": "North", "total": 1.0}], "unstableOrder"),
    # Every group key is in the ORDER BY: by name, by position, by alias.
    ("SELECT region, SUM(revenue) AS total FROM orders GROUP BY region ORDER BY total DESC, region",
     [{"region": "East", "total": 2.0}, {"region": "North", "total": 1.0}], None),
    ("SELECT region, SUM(revenue) AS total FROM orders GROUP BY 1 ORDER BY 2 DESC, 1",
     [{"region": "East", "total": 2.0}, {"region": "North", "total": 1.0}], None),
    ("SELECT upper(region) AS r, SUM(revenue) AS total FROM orders GROUP BY r ORDER BY r",
     [{"r": "EAST", "total": 2.0}, {"r": "NORTH", "total": 1.0}], None),
    ("SELECT region, SUM(revenue) AS total FROM orders GROUP BY ALL ORDER BY region",
     [{"region": "East", "total": 2.0}, {"region": "North", "total": 1.0}], None),
    # One group key missing from the ORDER BY.
    ("SELECT region, SUM(revenue) AS total FROM orders GROUP BY region, product_id ORDER BY region",
     [{"region": "East", "total": 2.0}, {"region": "North", "total": 1.0}], "unstableOrder"),
    # ROLLUP adds rows whose keys are NULL.
    ("SELECT region, SUM(revenue) AS total FROM orders GROUP BY ROLLUP (region) ORDER BY region",
     [{"region": "East", "total": 2.0}, {"region": "North", "total": 1.0}], "unstableOrder"),
    # Every output column in the ORDER BY: tied rows are the same row.
    ("SELECT region, revenue FROM orders ORDER BY region, revenue",
     [{"region": "East", "revenue": 2.0}, {"region": "North", "revenue": 1.0}], None),
    ("SELECT DISTINCT region, revenue FROM orders ORDER BY revenue, region",
     [{"region": "North", "revenue": 1.0}, {"region": "East", "revenue": 2.0}], None),
    # NaN and NULL are separate groups and sort apart, but count as one key value for the guard.
    ("SELECT region, SUM(revenue) AS total FROM orders GROUP BY region ORDER BY region",
     [{"region": math.nan, "total": 2.0}, {"region": None, "total": 1.0}], "unstableOrder"),
])
def test_theOrderMustBeUniqueByConstruction(sql, rows, reason):
    request, chart, table = _keyed(sql, rows)
    assert conv.resultRefusal(request, chart, table, False) == reason


# I1(e): filter spot checks


@pytest.mark.parametrize("python,sql,expected", [
    ("same", "same", ("match", None)),
    ("other", "same", ("differ", "filter")),
    ("fails", "same", ("differ", "filter")),
    ("same", "fails", ("differ", "filter")),
    ("fails", "fails", ("differ", "filter")),
])
def test_everyFilteredPairMustAgree(tmp_path, monkeypatch, python, sql, expected):
    def filtered(form, widget, filters):
        behaviour = python if form == "python" else sql
        if behaviour == "fails":
            return None
        if behaviour == "other" and filters == [{"orders.region": "North"}]:
            return _visible({**widget, "data": {"labels": ["North"], "datasets": [{"label": "Total Revenue", "data": [21]}]}})
        return _visible(widget)

    fakes = _Fakes(monkeypatch, plans={"q": _request("one")}, charts={_sql("one"): SAVED},
                   filterSets=[[{"orders.region": "East"}], [{"orders.region": "North"}]], filtered=filtered)
    store = _store(_config(_widget("w1", SAVED, query="q")))
    assert _run(tmp_path, store, "--write") == 0
    entry = _entries(tmp_path)["w1"]
    assert (entry["verdict"], entry.get("field")) == expected
    if expected[0] == "match":
        assert entry["filtersChecked"] == 2 and len(fakes.reruns) == 4
    else:
        assert store.writes() == []
        if python == sql == "fails":
            assert entry["filterDetail"] == "noComparableSet" and entry["filtersCompared"] == 0 and entry["filtersChecked"] == 2
        else:
            assert entry["filterIndex"] == (1 if python == "other" else 0)


def test_noFilterToCheckIsADiffer(tmp_path, monkeypatch):
    _Fakes(monkeypatch, plans={"q": _request("one")}, charts={_sql("one"): SAVED}, filterSets=[])
    store = _store(_config(_widget("w1", SAVED, query="q")))
    assert _run(tmp_path, store) == 0
    entry = _entries(tmp_path)["w1"]
    assert (entry["verdict"], entry["field"], entry["filtersChecked"]) == ("differ", "filter", 0)


def test_aBusySandboxDuringAFilterCheckFailsTheWidget(tmp_path, monkeypatch):
    def filtered(form, widget, filters):
        raise SandboxBusyError(BUSY_MESSAGE)

    _Fakes(monkeypatch, plans={"q": _request("one")}, charts={_sql("one"): SAVED}, filtered=filtered)
    store = _store(_config(_widget("w1", SAVED, query="q")))
    assert _run(tmp_path, store, "--write") == 0
    entry = _entries(tmp_path)["w1"]
    assert (entry["verdict"], entry["step"], entry["stage"]) == ("failed", "filter", "busy") and store.writes() == []


def test_theFilterSetsComeFromTheConfigAndTheTablesTheWidgetReads(monkeypatch):
    schemas = {
        "orders": pa.schema([("order_id", pa.int64()), ("order_date", pa.date32()), ("region", pa.string()),
                             ("status", pa.string()), ("note", pa.large_string())]),
        "stores": pa.schema([("store_name", pa.string()), ("opened", pa.timestamp("us"))]),
        "products": pa.schema([("price", pa.float64())]),
    }
    probes = []

    def probe(job, sql):
        probes.append(sql)
        if "COUNT(DISTINCT" in sql and "FROM \"orders\"" in sql:
            # region is referenced by the request: tried first; status has fewer values but only one is too few.
            return [{"d0": 4, "d1": 1, "d2": 30, "lo": "2025-03-01", "hi": "2025-09-01"}]
        if "COUNT(DISTINCT" in sql and "FROM \"stores\"" in sql:
            return [{"d0": 5, "lo": None, "hi": None}]
        if "FROM \"orders\"" in sql:
            return [{"v": "East", "n": 9}]
        return [{"v": "Harbor Store", "n": 1}]

    monkeypatch.setattr(conv, "_probe", probe)
    monkeypatch.setattr(conv, "_schemasOf", lambda job, tables: {name: schemas[name] for name in tables if name in schemas})
    job = SimpleNamespace(project=PROJECT, tables=frozenset({"orders", "stores", "products"}),
                          rerunTables=("orders", "stores", "products"), config={"page-1": {"filters": [{"orders.region": ["East", "West"]}, "ignored"]}})
    request = _request("x", sql="SELECT region, SUM(revenue) AS s FROM orders GROUP BY region ORDER BY region")
    widget = {"id": "w1", "generatedCode": "df = fetch_data_pl(projectId, 'stores')\nother = 'products'"}
    sets = conv._filterSets(job, "page-1", widget, request)
    assert sets == [
        [{"orders.region": ["East", "West"]}],
        [{"orders.region": "East"}],
        [{"orders.order_date": {"min": "2025-03-01", "max": "2025-09-01"}}],
        [{"stores.store_name": "Harbor Store"}],
    ]
    # The tables the SQL reads and the ones the Python names; a table with no text or date column costs no probe.
    assert not any("products" in sql for sql in probes)
    assert probes[0].startswith('SELECT COUNT(DISTINCT "region") AS d0, COUNT(DISTINCT "status") AS d1, COUNT(DISTINCT "note") AS d2')
    assert 'quantile_disc("order_date", 0.25) AS lo' in probes[0]


# I2: floats are equal only when the client draws them the same


@pytest.mark.parametrize("chartType,saved,new,same", [
    ("bar", 1407.75, 1407.7500000000002, True),
    # Close, but 1.0005 is shown as 1.001 from its shortest form and as 1.000 from its exact double value: refused.
    ("bar", 1.0005, 1.0005000000000002, False),
    ("bar", 0.0004999999999, 0.0005, False),
    ("bar", 2.0004999, 2.0004999000000001, True),
    ("bar", -0.0001, 0.0001, False),
    ("radar", 1407.75, 1407.7500000000002, False),
    ("radar", 1407.75, 1407.75, True),
    ("pie", 33.3333333333, 33.3333333333 * (1 + 1e-15), True),
])
def test_floatsMustLookTheSameInTheClient(chartType, saved, new, same):
    a = _bar(["x"], [saved], chartType=chartType)
    b = _bar(["x"], [new], chartType=chartType)
    assert (conv.visibleDifference(a, b) is None) is same


@pytest.mark.parametrize("chartType", ["scatter", "bubble"])
def test_pointFloatsAreExact(chartType):
    point = {"x": 1.25, "y": 2.5} if chartType == "scatter" else {"x": 1.25, "y": 2.5, "r": 3.0}
    saved = {"chartType": chartType, "title": "t", "xLabels": "X", "yLabels": "Y", "data": {"datasets": [{"label": "S", "data": [point]}]}}
    close = copy.deepcopy(saved)
    close["data"]["datasets"][0]["data"][0]["x"] = 1.2500000000000002
    assert conv.visibleDifference(saved, copy.deepcopy(saved)) is None
    assert conv.visibleDifference(saved, close) == "data.datasets[0].data[0].x"


# I3: schema reads are memoised for the job


def test_eachTableSchemaIsReadOncePerJob(tmp_path, monkeypatch):
    import utils.tableSchemas as tableSchemasModule

    reads = []

    def storedTableSchema(projectId, tableName, leaveHeadroom=False):
        reads.append(tableName)
        return pa.schema([("region", pa.string())])

    monkeypatch.setattr(tableSchemasModule, "storedTableSchema", storedTableSchema)
    fakes = _Fakes(monkeypatch, plans={"q": _request("one")}, charts={_sql("one"): SAVED})
    grounded = []
    original = conv._Engine

    def engine(replay):
        built = original(replay)
        invoke = built.invoke

        def grounding(metadata, prompt, project):
            # What the workflow's ground node does for every candidate.
            grounded.append(tableSchemasModule.tableSchemas(project, ["orders"], skipUnreadable=True))
            return invoke(metadata, prompt, project)

        built.invoke = grounding
        return built

    monkeypatch.setattr(conv, "_Engine", engine)
    store = _store(_config(_widget("w1", SAVED, query="q"), _widget("w2", SAVED, query="q")))
    assert _run(tmp_path, store) == 0
    assert len(grounded) == 2 and all(set(schemas) == {"orders"} for schemas in grounded)
    assert reads == ["orders"]
    # Restored after the job: a later read goes to storage again.
    tableSchemasModule.storedTableSchema(PROJECT, "orders")
    assert reads == ["orders", "orders"]
    assert fakes.prompts == ["q", "q"]


# M4: the storage client


class _FakeBucket:
    def __init__(self):
        self.uploads = []

    def upload(self, path, file, file_options=None):
        self.uploads.append((path, bytes(file), dict(file_options or {})))


class _FakeQuery:
    def __init__(self, log, rows):
        self.log, self.rows = log, rows

    def select(self, columns):
        self.log.append(("select", columns))
        return self

    def eq(self, column, value):
        self.log.append(("eq", column, value))
        return self

    def execute(self):
        return SimpleNamespace(data=self.rows)

    def update(self, *_args, **_kwargs):
        raise AssertionError("the job never writes the project row")


def test_theStorageStoreUsesTheServicesCallsAndReadsTheProjectRowOnly(monkeypatch):
    import utils.projectStorage

    bucket = _FakeBucket()
    queries = []
    client = SimpleNamespace(
        storage=SimpleNamespace(from_=lambda name: bucket if name == "AnalyticsHub" else None),
        table=lambda name: _FakeQuery(queries, [{"modifiedAt": "2026-11-10T08:00:00+00:00"}]) if name == "Projects" else None,
    )
    reads = []
    monkeypatch.setattr(utils.projectStorage, "readBytes", lambda project, name: reads.append((project, name)) or b"{}")
    store = conv.StorageStore(PROJECT, client=client)

    store.write("dashboardConfig.backup-x.json", b"old", overwrite=False)
    store.write(CONFIG, b"new", overwrite=True)
    assert bucket.uploads == [
        (f"{PROJECT}/dashboardConfig.backup-x.json", b"old", {"upsert": "false"}),
        (f"{PROJECT}/{CONFIG}", b"new", {"upsert": "true"}),
    ]
    assert store.read(CONFIG) == b"{}" and reads == [(PROJECT, CONFIG)]
    assert store.projectModifiedAt() == "2026-11-10T08:00:00+00:00"
    assert queries == [("select", "modifiedAt"), ("eq", "projectId", PROJECT)]


def test_theStorageStoreSendsXUpsertFalseForTheBackupAndTrueForTheConfig():
    """Through the real storage3 client: the never-overwrite guarantee is the header storage reads."""
    from storage3 import SyncStorageClient

    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append((request.method, request.url.path, request.headers.get("x-upsert")))
        return httpx.Response(200, json={"Key": "AnalyticsHub/x", "Id": "1"})

    storage = SyncStorageClient("http://storage.test/storage/v1", {"Authorization": "Bearer test-only"},
                                http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    store = conv.StorageStore(PROJECT, client=SimpleNamespace(storage=storage, table=None))
    store.write("dashboardConfig.backup-x.json", b"old", overwrite=False)
    store.write(CONFIG, b"new", overwrite=True)
    assert sent == [
        ("POST", f"/storage/v1/object/AnalyticsHub/{PROJECT}/dashboardConfig.backup-x.json", "false"),
        ("POST", f"/storage/v1/object/AnalyticsHub/{PROJECT}/{CONFIG}", "true"),
    ]


# Round 2, R3: a match needs one filtered comparison that both forms ran


def test_aMatchNeedsOneFilterSetWhereBothFormsRan(tmp_path, monkeypatch):
    def filtered(form, widget, filters):
        # The first set empties both forms (both fail); the second is compared.
        return None if filters == [{"orders.region": "Nowhere"}] else _visible(widget)

    _Fakes(monkeypatch, plans={"q": _request("one")}, charts={_sql("one"): SAVED},
           filterSets=[[{"orders.region": "Nowhere"}], [{"orders.region": "East"}]], filtered=filtered)
    store = _store(_config(_widget("w1", SAVED, query="q")))
    assert _run(tmp_path, store) == 0
    entry = _entries(tmp_path)["w1"]
    assert (entry["verdict"], entry["filtersChecked"], entry["filtersCompared"]) == ("match", 2, 1)


# Round 2, R4: no LangSmith tracing either


def test_noLangSmithTracingForTheWholeJob(tmp_path, monkeypatch):
    import langsmith.utils
    from langchain_core.tracers import context as tracerContext

    for name in ("LANGSMITH_TRACING", "LANGCHAIN_TRACING_V2", "LANGCHAIN_TRACING"):
        monkeypatch.setenv(name, "true")
    monkeypatch.setenv("LANGSMITH_API_KEY", "ls-test-only")
    monkeypatch.setenv("LANGCHAIN_API_KEY", "ls-test-only")
    langsmith.utils.get_env_var.cache_clear()
    # LangSmith caches what it read: prime the cache with tracing on, as a process that traced before would have.
    assert langsmith.utils.tracing_is_enabled() is True
    seen = []

    class Workflow:
        def invoke(self, state, config=None):
            seen.append({
                "switches": {name: os.environ.get(name) for name in ("LANGSMITH_TRACING", "LANGCHAIN_TRACING_V2", "LANGCHAIN_TRACING")},
                "keys": [name for name in ("LANGSMITH_API_KEY", "LANGCHAIN_API_KEY") if name in os.environ],
                "langsmith": langsmith.utils.tracing_is_enabled(),
                "langchain": tracerContext._tracing_v2_is_enabled(),
                "config": config,
            })
            return {"finalOutput": {"response": "?"}}

    real = conv._Engine

    def engine(replay):
        built = real.__new__(real)
        built.engine, built.replay, built.failure, built.knownMetadata = "sql", replay, None, None
        from nubrix.workflows import sqlChartWorkflow

        built.module, built.workflow = sqlChartWorkflow, Workflow()
        return built

    _Fakes(monkeypatch)
    monkeypatch.setattr(conv, "_Engine", engine)
    try:
        for mode in ([], ["--write"]):
            assert _run(tmp_path, _store(_config(_widget("w1", SAVED, query="q"))), *mode) == 0
        inside = {"switches": {"LANGSMITH_TRACING": "false", "LANGCHAIN_TRACING_V2": "false", "LANGCHAIN_TRACING": "false"},
                  "keys": [], "langsmith": False, "langchain": False, "config": None}
        assert seen == [inside, inside]
        # Put back afterwards, and read afresh.
        assert os.environ["LANGSMITH_TRACING"] == "true" and os.environ["LANGSMITH_API_KEY"] == "ls-test-only"
        assert langsmith.utils.tracing_is_enabled() is True
    finally:
        monkeypatch.undo()
        langsmith.utils.get_env_var.cache_clear()


# Round 2, R5: the real render and the real filtered re-run


def test_theRefreshRenderIsUnfilteredLenientAndWaitsForASlot(monkeypatch):
    import nubrix.components.chartEngine as chartEngine

    request = _request("one")
    table = pa.Table.from_pylist([{"region": "East", "revenue": 10.5}, {"region": "North", "revenue": 20}])
    calls = []

    def render(manager, projectId, request_, rerunTables, **kwargs):
        calls.append((manager, projectId, request_, rerunTables, kwargs))
        # What the real render does last: build the chart from the launcher's rows.
        return chartEngine.buildChart(request_, table, True, True)

    monkeypatch.setattr(conv, "renderChartRequest", render)
    manager, tables = object(), ("orders", "archive")
    chart, rows, truncated = conv._renderWithResult(manager, PROJECT, request, tables)
    assert calls == [(manager, PROJECT, request, tables, {"filters": None, "lenient": True, "waitForSlot": True})]
    assert rows is table and truncated is True and chart["data"]["labels"] == ["East", "North"]


def test_theFilteredRerunIsTheDashboardsOwn(monkeypatch):
    from api.services.dashboardService import DashboardService

    calls = []
    answer = ({"id": "w1"}, {"data": 1})

    def rerun(widget, filters, projectId, rerunTables):
        calls.append((widget, filters, projectId, rerunTables))
        return answer

    monkeypatch.setattr(DashboardService, "_rerunWidgetProduced", staticmethod(rerun))
    widget, filters, tables = {"id": "w1"}, [{"orders.region": "East"}], ("orders", "archive")
    assert conv._rerunUnderFilter(widget, filters, PROJECT, tables) is answer
    assert len(calls) == 1 and calls[0][0] is widget and calls[0][1] is filters and calls[0][2:] == (PROJECT, tables)


# Round 2, R6: float sums for charts that show raw numbers


ORDER_SCHEMAS = {"orders": pa.schema([("region", pa.string()), ("revenue", pa.float64()), ("quantity", pa.int64()),
                                      ("price", pa.decimal128(10, 2)), ("weight", pa.float32())])}


@pytest.mark.parametrize("expression,refused", [
    ("SUM(revenue)", True),
    ("AVG(revenue)", True),
    ("STDDEV(revenue)", True),
    ("VAR_POP(revenue)", True),
    ("MEDIAN(revenue)", True),
    ("quantile_cont(revenue, 0.5)", True),
    ("SUM(weight)", True),
    ("SUM(quantity * 1.5)", True),
    ("SUM(quantity / 2)", True),
    ("SUM(not_a_column)", True),
    ("ROUND(SUM(revenue), 2)", False),
    ("ROUND((AVG(revenue)), 1)", False),
    ("SUM(quantity)", False),
    ("AVG(quantity)", True),
    ("SUM(price)", False),
    ("SUM(quantity * 2 + 1)", False),
    ("SUM(CAST(revenue AS BIGINT))", False),
    ("quantile_disc(quantity, 0.5)", False),
    ("MIN(revenue)", False),
    ("COUNT(revenue)", False),
])
def test_floatAggregatesAreFound(expression, refused):
    sql = f"SELECT region, {expression} AS v FROM orders GROUP BY region ORDER BY region"
    assert conv.floatAggregate(sql, ORDER_SCHEMAS) is refused


@pytest.mark.parametrize("chartType,field", [("scatter", "floatAggregate"), ("radar", "floatAggregate"), ("bar", None)])
def test_aFloatSumIsRefusedForChartsThatShowRawNumbers(tmp_path, monkeypatch, chartType, field):
    sql = "SELECT region, SUM(revenue) AS revenue FROM orders GROUP BY region ORDER BY region"
    request = _request("x", chartType=chartType, sql=sql)
    fakes = _Fakes(monkeypatch, plans={"q": request}, charts={sql: SAVED})
    read = []
    monkeypatch.setattr(conv, "_schemasOf", lambda job, tables: read.append(tables) or ORDER_SCHEMAS)
    store = _store(_config(_widget("w1", SAVED, query="q")))
    assert _run(tmp_path, store) == 0
    entry = _entries(tmp_path)["w1"]
    if field is None:
        # A bar shows three decimals: the float rule does not apply, and the widget goes on to the render. The schema
        # is still read once, for the alias check every chart type gets.
        assert read == [["orders"]] and len(fakes.renders) == 1
    else:
        assert (entry["verdict"], entry["field"]) == ("differ", field) and fakes.renders == [] and read == [["orders"]]


# Round 3, N1: the order rule holds at any row count


def _cardCase(sql, rows, column):
    request = ChartRequest.model_validate({"chartType": "card", "title": "t", "sql": sql, "encoding": {"value": column}})
    value = rows[0][column] if rows else 0
    return request, {"chartType": "card", "title": "t", "label": column, "data": value}, pa.Table.from_pylist(rows) if rows else \
        pa.table({column: pa.array([], pa.float64())})


@pytest.mark.parametrize("kind,sql,rows,reason", [
    # One year of data today; a second year later has no order.
    ("bar", "SELECT EXTRACT(year FROM order_date) AS y, SUM(quantity) AS total FROM orders GROUP BY 1",
     [{"y": 2025, "total": 3}], "unstableOrder"),
    ("bar", "SELECT region, SUM(revenue) AS total FROM orders GROUP BY region", [], "unstableOrder"),
    ("bar", "SELECT region, SUM(revenue) AS total FROM orders GROUP BY region ORDER BY region", [{"region": "East", "total": 1.0}], None),
    # DISTINCT ON picks an arbitrary row of each group.
    ("card", "SELECT DISTINCT ON (region) revenue FROM orders WHERE region = 'EU'", [{"revenue": 1.0}], "unstableOrder"),
    ("card", "SELECT revenue FROM orders WHERE order_id = 7", [{"revenue": 1.0}], "unstableOrder"),
    ("card", "SELECT SUM(revenue) AS total FROM orders HAVING SUM(revenue) > 0", [{"total": 1.0}], "unstableOrder"),
    # One row by construction: an aggregate with no GROUP BY.
    ("card", "SELECT sum(revenue) AS total FROM orders", [{"total": 1.0}], None),
    ("card", "SELECT COUNT(*) AS total FROM orders WHERE region = 'East'", [{"total": 9}], None),
    ("card", "SELECT ROUND(SUM(revenue) / NULLIF(COUNT(*), 0), 2) AS total FROM orders", [{"total": 1.5}], None),
])
def test_theOrderRuleHoldsAtAnyRowCount(kind, sql, rows, reason):
    if kind == "card":
        request, chart, table = _cardCase(sql, rows, list(rows[0])[0] if rows else "total")
    else:
        names = list(rows[0]) if rows else ["region", "total"]
        chart = _bar([row[names[0]] for row in rows], [row[names[1]] for row in rows])
        request = _request("x", sql=sql)
        table = pa.Table.from_pylist(rows) if rows else pa.table({names[0]: pa.array([], pa.string()), names[1]: pa.array([], pa.float64())})
    assert conv.resultRefusal(request, chart, table, False) == reason


# Round 3, N2: float aggregates resolved through every scope


@pytest.mark.parametrize("sql,refused", [
    # A CTE that casts to DOUBLE, then a SUM over it.
    ("WITH s AS (SELECT region, CAST(price AS DOUBLE) AS price FROM orders) SELECT region, SUM(price) AS v FROM s GROUP BY region ORDER BY region", True),
    # A subquery that renames a double column to an integer column's name.
    ("SELECT region, SUM(quantity) AS v FROM (SELECT region, revenue AS quantity FROM orders) AS t GROUP BY region ORDER BY region", True),
    # Welford in doubles, whatever the input.
    ("SELECT region, STDDEV_SAMP(quantity) AS v FROM orders GROUP BY region ORDER BY region", True),
    ("SELECT region, VARIANCE(price) AS v FROM orders GROUP BY region ORDER BY region", True),
    # AVG is exact only over DECIMAL.
    ("SELECT region, AVG(quantity) AS v FROM orders GROUP BY region ORDER BY region", True),
    ("SELECT region, AVG(price) AS v FROM orders GROUP BY region ORDER BY region", False),
    ("SELECT region, SUM(CAST(quantity AS DOUBLE)) AS v FROM orders GROUP BY region ORDER BY region", True),
    # Integers through a CTE, a subquery and a table alias stay exact.
    ("WITH s AS (SELECT region, quantity FROM orders) SELECT region, SUM(quantity) AS v FROM s GROUP BY region ORDER BY region", False),
    ("SELECT region, SUM(q) AS v FROM (SELECT region, quantity * 2 AS q FROM orders) AS t GROUP BY region ORDER BY region", False),
    ("SELECT o.region, SUM(o.quantity) AS v FROM orders AS o GROUP BY o.region ORDER BY o.region", False),
    ("WITH s AS (SELECT region, SUM(quantity) AS q FROM orders GROUP BY region) SELECT region, SUM(q) AS v FROM s GROUP BY region ORDER BY region", False),
    # Rounding stays the exemption.
    ("WITH s AS (SELECT region, CAST(price AS DOUBLE) AS p FROM orders) SELECT region, round(SUM(p), 2) AS v FROM s GROUP BY region ORDER BY region", False),
    ("SELECT region, round(SUM(revenue), 2) AS v FROM orders GROUP BY region ORDER BY region", False),
    # A name nothing binds to.
    ("WITH s AS (SELECT region FROM orders) SELECT region, SUM(quantity) AS v FROM s GROUP BY region ORDER BY region", True),
    # No float aggregate at all.
    ("SELECT region, COUNT(*) AS v FROM orders GROUP BY region ORDER BY region", False),
])
def test_floatAggregatesAreResolvedThroughEveryScope(sql, refused):
    assert conv.floatAggregate(sql, ORDER_SCHEMAS) is refused


# Round 3, N3: a GROUP BY or ORDER BY name that is both an alias and an input column


@pytest.mark.parametrize("sql,shadows", [
    ("SELECT upper(region) AS region, SUM(revenue) AS t FROM orders GROUP BY region ORDER BY region", True),
    # The input column is not named anywhere else in the query: the table schema shows it.
    ("SELECT upper(note) AS region, SUM(revenue) AS t FROM orders GROUP BY region ORDER BY region", True),
    ("SELECT region AS region, SUM(revenue) AS t FROM orders GROUP BY region ORDER BY region", False),
    ("SELECT region, SUM(revenue) AS t FROM orders GROUP BY region ORDER BY region", False),
    ("SELECT EXTRACT(year FROM order_date) AS y, SUM(revenue) AS t FROM orders GROUP BY y ORDER BY y", False),
    ("SELECT upper(region) AS r, SUM(revenue) AS t FROM orders GROUP BY r ORDER BY r", False),
    # A CTE column of the same name is an input column too.
    ("WITH s AS (SELECT region AS label, revenue FROM orders) SELECT upper(label) AS label, SUM(revenue) AS t FROM s GROUP BY label ORDER BY label", True),
])
def test_anAliasThatShadowsAnInputColumnIsFound(sql, shadows):
    schemas = {"orders": pa.schema([("region", pa.string()), ("note", pa.string()), ("revenue", pa.float64()), ("order_date", pa.date32())])}
    assert conv.aliasShadowsColumn(sql, schemas) is shadows


def test_anAliasThatShadowsAColumnIsAnUnstableOrderWithoutARun(tmp_path, monkeypatch):
    sql = "SELECT upper(region) AS region, SUM(revenue) AS revenue FROM orders GROUP BY region ORDER BY region"
    fakes = _Fakes(monkeypatch, plans={"q": _request("x", sql=sql)}, charts={sql: SAVED})
    store = _store(_config(_widget("w1", SAVED, query="q")))
    assert _run(tmp_path, store) == 0
    entry = _entries(tmp_path)["w1"]
    assert (entry["verdict"], entry["field"], entry["reason"]) == ("differ", "unstableOrder", "aliasShadowsColumn")
    assert fakes.renders == []


# Round 3: the reviewer's ordinary shapes still pass (a representative handful)

ORDINARY_SCHEMAS = {"orders": pa.schema([
    ("category", pa.string()), ("region", pa.string()), ("status", pa.string()), ("customer", pa.string()),
    ("order_date", pa.date32()), ("revenue", pa.float64()), ("quantity", pa.int64()),
])}


@pytest.mark.parametrize("sql,columns", [
    ("SELECT category, SUM(revenue) AS total FROM orders GROUP BY category ORDER BY category", ["category", "total"]),
    ("SELECT category, COUNT(*) AS n FROM orders GROUP BY 1 ORDER BY 1", ["category", "n"]),
    ("SELECT date_trunc('month', order_date) AS month, SUM(revenue) AS total FROM orders GROUP BY 1 ORDER BY 1", ["month", "total"]),
    ("SELECT EXTRACT(year FROM order_date) AS y, AVG(revenue) AS a FROM orders GROUP BY y ORDER BY y", ["y", "a"]),
    ("SELECT region, status, SUM(revenue) AS total FROM orders GROUP BY region, status ORDER BY region, status", ["region", "status", "total"]),
    ("SELECT region, SUM(revenue) AS total FROM orders GROUP BY region ORDER BY total DESC, region", ["region", "total"]),
    ("SELECT region, COUNT(*) FILTER (WHERE status = 'paid') AS c FROM orders GROUP BY region ORDER BY region", ["region", "c"]),
    ("SELECT CASE WHEN revenue > 100 THEN 'big' ELSE 'small' END AS b, COUNT(*) AS n FROM orders GROUP BY 1 ORDER BY 1", ["b", "n"]),
    ("SELECT region, ROUND(AVG(TRY_CAST(revenue AS DOUBLE)), 2) AS a FROM orders GROUP BY region ORDER BY region", ["region", "a"]),
    ("SELECT revenue, quantity FROM orders ORDER BY revenue, quantity", ["revenue", "quantity"]),
    ("SELECT region, SUM(revenue) / SUM(SUM(revenue)) OVER () AS share FROM orders GROUP BY region ORDER BY region", ["region", "share"]),
    ("WITH s AS (SELECT region, revenue FROM orders WHERE revenue > 0) SELECT region, SUM(revenue) AS t FROM s GROUP BY region ORDER BY region", ["region", "t"]),
])
def test_ordinaryShapesStillPass(sql, columns):
    assert conv.sqlRefusal(sql) is None
    assert conv.orderIsUnique(sql, columns) is True
    assert conv.aliasShadowsColumn(sql, ORDINARY_SCHEMAS) is False


# Round 4: three narrowings that keep every false match out

# The generator prompt's example schema (synthetic): the tables its example SQLs read.
PROMPT_SCHEMAS = {
    "orders": pa.schema([("order_id", pa.int64()), ("order_date", pa.date32()), ("total_amount", pa.float64()),
                         ("status", pa.string()), ("channel", pa.string()), ("store_id", pa.int64()),
                         ("customer_id", pa.int64()), ("discount_amount", pa.float64())]),
    "order_items": pa.schema([("order_id", pa.int64()), ("product_id", pa.int64()), ("quantity", pa.int64()),
                              ("unit_price", pa.decimal128(10, 2))]),
    "products": pa.schema([("product_id", pa.int64()), ("product_name", pa.string()), ("category", pa.string()),
                           ("list_price", pa.decimal128(10, 2))]),
    "stores": pa.schema([("store_id", pa.int64()), ("region", pa.string()), ("floor_area_sqm", pa.float64()),
                         ("latitude", pa.float64()), ("longitude", pa.float64()), ("store_name", pa.string())]),
    "customers": pa.schema([("customer_id", pa.int64()), ("full_name", pa.string()), ("city", pa.string())]),
}
PROMPT_PIE = '''SELECT COALESCE("status", 'Unknown') AS status, COUNT(*) AS order_count FROM "orders" GROUP BY ALL ORDER BY order_count DESC, status'''
PROMPT_HISTOGRAM = '''WITH binned AS (SELECT CAST(floor("total_amount" / 50) AS INTEGER) AS bin FROM "orders" WHERE "total_amount" IS NOT NULL) SELECT CAST(bin * 50 AS VARCHAR) || '-' || CAST((bin + 1) * 50 AS VARCHAR) AS value_range, COUNT(*) AS order_count FROM binned GROUP BY bin ORDER BY bin'''
PROMPT_SCATTER = '''SELECT p."list_price" AS list_price, COALESCE(SUM(oi."quantity"), 0) AS units_sold, p."category" AS category FROM "products" AS p LEFT JOIN "order_items" AS oi ON oi."product_id" = p."product_id" WHERE p."list_price" IS NOT NULL GROUP BY p."product_id", p."list_price", p."category" ORDER BY category, list_price, p."product_id"'''
PROMPT_RADAR = '''SELECT p."category" AS category, round(COALESCE(SUM(oi."quantity" * oi."unit_price") FILTER (WHERE o."channel" ILIKE 'online'), 0), 2) AS online_revenue, round(COALESCE(SUM(oi."quantity" * oi."unit_price") FILTER (WHERE o."channel" ILIKE 'in-store'), 0), 2) AS in_store_revenue FROM "order_items" AS oi JOIN "orders" AS o ON o."order_id" = oi."order_id" JOIN "products" AS p ON p."product_id" = oi."product_id" GROUP BY ALL ORDER BY category'''
PROMPT_CARD = '''SELECT round(100.0 * COUNT(*) FILTER (WHERE "discount_amount" > 0) / NULLIF(COUNT(*), 0), 1) AS discounted_order_pct FROM "orders"'''
PROMPT_PIVOT = '''SELECT s."region" AS region, 'Q' || CAST(quarter(o."order_date") AS VARCHAR) AS order_quarter, SUM(o."total_amount") AS revenue FROM "orders" AS o JOIN "stores" AS s ON s."store_id" = o."store_id" WHERE o."order_date" >= DATE '2024-01-01' AND o."order_date" < DATE '2025-01-01' GROUP BY ALL ORDER BY order_quarter, region'''
PROMPT_POLAR = '''SELECT dayname("order_date") AS weekday, COUNT(*) AS order_count FROM "orders" GROUP BY ALL ORDER BY MIN(isodow("order_date"))'''


# Round 4, ruling 1: a bare ORDER BY name binds to the alias


@pytest.mark.parametrize("sql,shadows", [
    # The generator prompt's pie: GROUP BY ALL groups by the alias's expression, and a bare ORDER BY name sorts the alias.
    (PROMPT_PIE, False),
    ("SELECT region, SUM(revenue) AS revenue FROM orders GROUP BY region ORDER BY revenue DESC, region", False),
    ("SELECT upper(region) AS region, SUM(revenue) AS t FROM orders GROUP BY ALL ORDER BY region", False),
    # A GROUP BY name binds to the input column.
    ("SELECT upper(region) AS region, SUM(revenue) AS t FROM orders GROUP BY region", True),
    # A name inside an ORDER BY expression binds to the input column.
    ("SELECT upper(region) AS region, SUM(revenue) AS t FROM orders GROUP BY ALL ORDER BY lower(region)", True),
    # Window keys bind to the input column.
    ("SELECT upper(region) AS region, revenue, rank() OVER (PARTITION BY region ORDER BY revenue) AS r FROM orders "
     "ORDER BY region, revenue, r", True),
    ("SELECT upper(region) AS region, revenue, SUM(revenue) OVER (ORDER BY region) AS s FROM orders ORDER BY 1, 2, 3", True),
])
def test_aBareOrderByNameIsTheAlias(sql, shadows):
    schemas = {**PROMPT_SCHEMAS, "orders": pa.schema([("region", pa.string()), ("revenue", pa.float64()),
                                                      ("status", pa.string())])}
    assert conv.aliasShadowsColumn(sql, schemas) is shadows


# Round 4, ruling 2: CASE and COALESCE inside a float-prone aggregate


@pytest.mark.parametrize("expression,refused", [
    ("SUM(CASE WHEN region = 'East' THEN 1 ELSE 0 END)", False),
    ("SUM(CASE WHEN region = 'East' THEN quantity END)", False),
    ("SUM(CASE WHEN region = 'East' THEN price ELSE 0 END)", False),
    ("SUM(CASE region WHEN 'East' THEN 1 WHEN 'North' THEN 2 ELSE NULL END)", False),
    ("SUM(COALESCE(quantity, 0))", False),
    ("SUM(CASE WHEN region = 'East' THEN revenue ELSE 0 END)", True),
    ("SUM(CASE WHEN region = 'East' THEN quantity ELSE weight END)", True),
    ("SUM(CASE WHEN region = 'East' THEN 1 ELSE 0.5 END)", True),
    ("SUM(CASE WHEN region = 'East' THEN NULL END)", True),
    ("SUM(COALESCE(quantity, revenue))", True),
    ("AVG(CASE WHEN region = 'East' THEN 1 ELSE 0 END)", True),
])
def test_caseAndCoalesceAreExactOnlyWhenEveryBranchIs(expression, refused):
    sql = f"SELECT region, {expression} AS v FROM orders GROUP BY region ORDER BY region"
    assert conv.floatAggregate(sql, ORDER_SCHEMAS) is refused


# Round 4, ruling 3: an ORDER BY key that is not an output column


@pytest.mark.parametrize("sql,columns,unique", [
    # Rule (a): every GROUP BY key is in the ORDER BY, though one is not shown.
    (PROMPT_HISTOGRAM, ["value_range", "order_count"], True),
    (PROMPT_SCATTER, ["list_price", "units_sold", "category"], True),
    ("SELECT region, SUM(revenue) AS t FROM orders GROUP BY region, product_id ORDER BY region, product_id", ["region", "t"], True),
    # Rule (b): every output column is in the ORDER BY, with a hidden key as well.
    ("SELECT region, revenue FROM orders ORDER BY order_id, region, revenue", ["region", "revenue"], True),
    # Neither rule: refused as before.
    (PROMPT_POLAR, ["weekday", "order_count"], False),
    ("SELECT region, SUM(revenue) AS t FROM orders GROUP BY region ORDER BY MIN(order_date)", ["region", "t"], False),
    ("SELECT region, revenue FROM orders ORDER BY order_id", ["region", "revenue"], False),
    ("SELECT region, SUM(revenue) AS t FROM orders GROUP BY region, product_id ORDER BY product_id", ["region", "t"], False),
])
def test_aHiddenOrderKeyCountsWhenTheOrderIsUniqueByConstruction(sql, columns, unique):
    assert conv.orderIsUnique(sql, columns) is unique


@pytest.mark.parametrize("sql,rows,reason", [
    # A hidden key: the order is unique by construction, so today's rows are not checked (and cannot be).
    (PROMPT_HISTOGRAM, [{"value_range": "0-50", "order_count": 3}, {"value_range": "50-100", "order_count": 3}], None),
    ("SELECT region, SUM(revenue) AS t FROM orders GROUP BY region, product_id ORDER BY region, product_id",
     [{"region": "East", "t": 1.0}, {"region": "East", "t": 2.0}], None),
    # Every key shown: the guard still reads today's rows.
    ("SELECT region, SUM(revenue) AS t FROM orders GROUP BY region ORDER BY region",
     [{"region": math.nan, "t": 2.0}, {"region": None, "t": 1.0}], "unstableOrder"),
    # A hidden key that is not unique by construction.
    ("SELECT region, SUM(revenue) AS t FROM orders GROUP BY region ORDER BY MIN(order_date)",
     [{"region": "East", "t": 2.0}, {"region": "North", "t": 1.0}], "unstableOrder"),
    ("SELECT region, SUM(revenue) AS t FROM orders GROUP BY region ORDER BY MIN(order_date)",
     [{"region": "East", "t": 2.0}], "unstableOrder"),
])
def test_theGuardReadsOnlyShownKeys(sql, rows, reason):
    request, chart, table = _keyed(sql, rows)
    assert conv.resultRefusal(request, chart, table, False) == reason


# Round 4: the generator prompt's example SQLs that now pass every static rule


@pytest.mark.parametrize("chartType,sql", [
    ("pie", PROMPT_PIE),
    ("histogram", PROMPT_HISTOGRAM),
    ("scatter", PROMPT_SCATTER),
    ("radar", PROMPT_RADAR),
    ("card", PROMPT_CARD),
    ("pivot", PROMPT_PIVOT),
])
def test_thePromptExamplesPassEveryStaticRule(chartType, sql):
    tree = sqlglot.parse_one(sql, read="duckdb")
    columns = [item.alias_or_name for item in tree.selects]
    assert conv.sqlRefusal(sql) is None
    assert conv.aliasShadowsColumn(sql, PROMPT_SCHEMAS) is False
    assert chartType not in conv.EXACT_FLOAT_TYPES or conv.floatAggregate(sql, PROMPT_SCHEMAS) is False
    assert conv.singleRowByConstruction(sql) or conv.orderIsUnique(sql, columns)


# Round 5: the checks read the tables a dashboard refresh reads


INACTIVE_METADATA = {
    "orders": {"shape": [4, 2], "columns": [{"name": "region", "type": "object"}, {"name": "revenue", "type": "float64"}]},
    "archive": {"shape": [2, 1], "columns": [{"name": "region", "type": "object"}], "isActive": False},
    "stores": {"shape": [3, 1], "columns": [{"name": "region", "type": "object"}], "isActive": True},
    "_meta": {"note": "not a table"},
}


def test_theRefreshAndTheFilterCheckReadInactiveTablesTooButTheModelDoesNot(tmp_path, monkeypatch):
    import nubrix.components.sqlCheck as sqlCheck

    fakes = _Fakes(monkeypatch, plans={"q": _request("one")}, charts={_sql("one"): SAVED})
    checked = []
    realCheck = sqlCheck.checkSql
    monkeypatch.setattr(sqlCheck, "checkSql", lambda sql, tables: checked.append(tables) or realCheck(sql, tables))
    store = FakeStore({CONFIG: _bytes(_config(_widget("w1", SAVED, query="q"))),
                       "metadata.json": json.dumps(INACTIVE_METADATA).encode("utf-8")})
    assert _run(tmp_path, store) == 0
    assert _entries(tmp_path)["w1"]["verdict"] == "match"
    # A refresh reads every table, active first and then inactive, each in metadata order (`_metadataTableNames`).
    expected = ("orders", "stores", "archive")
    assert [render["rerunTables"] for render in fakes.renders] == [expected]
    assert fakes.rerunTables and all(tables == expected for tables in fakes.rerunTables)
    # The model and the SQL check see only the active tables.
    assert [sorted(metadata) for metadata in fakes.metadatas] == [["orders", "stores"]]
    assert checked and all(set(tables) == {"orders", "stores"} for tables in checked)


def test_theRerunTablesAreAnOrderedTupleNotASet(tmp_path, monkeypatch):
    from api.services.dashboardService import _metadataTableNames

    _Fakes(monkeypatch, plans={"q": _request("one")}, charts={_sql("one"): SAVED})
    jobs = []
    monkeypatch.setattr(conv, "_filterSets", lambda job, pageId, widget, request: jobs.append(job) or [[{"orders.region": "East"}]])
    store = FakeStore({CONFIG: _bytes(_config(_widget("w1", SAVED, query="q"))),
                       "metadata.json": json.dumps(INACTIVE_METADATA).encode("utf-8")})
    assert _run(tmp_path, store) == 0
    assert len(jobs) == 1
    assert type(jobs[0].rerunTables) is tuple
    assert jobs[0].rerunTables == _metadataTableNames(INACTIVE_METADATA) == ("orders", "stores", "archive")
    assert jobs[0].tables == frozenset({"orders", "stores"})


# Round 6, I1: the tables the saved Python reads


def test_pythonThatReadsATableTheRequestDoesNotIsRefused(tmp_path, monkeypatch):
    code = _python("t") + "\nold = fetch_data_pl('" + PROJECT + "', 'archive')"
    fakes = _Fakes(monkeypatch, plans={"q": _request("one")}, charts={_sql("one"): SAVED})
    store = FakeStore({CONFIG: _bytes(_config(_widget("w1", SAVED, code=code, query="q"))),
                       "metadata.json": json.dumps(INACTIVE_METADATA).encode("utf-8")})
    assert _run(tmp_path, store) == 0
    entry = _entries(tmp_path)["w1"]
    # A filter on `archive` (the dashboard offers every stored table's columns) narrows the Python and never the SQL.
    assert (entry["verdict"], entry["field"], entry["reason"]) == ("differ", "filter", "pythonReadsOtherTable")
    assert fakes.reruns == []
    # The model still saw only the active tables.
    assert [sorted(metadata) for metadata in fakes.metadatas] == [["orders", "stores"]]


def test_pythonThatReadsOnlyTheRequestsTablesGoesOnToTheFilterCheck(tmp_path, monkeypatch):
    fakes = _Fakes(monkeypatch, plans={"q": _request("one")}, charts={_sql("one"): SAVED})
    store = FakeStore({CONFIG: _bytes(_config(_widget("w1", SAVED, query="q"))),
                       "metadata.json": json.dumps(INACTIVE_METADATA).encode("utf-8")})
    assert _run(tmp_path, store) == 0
    assert _entries(tmp_path)["w1"]["verdict"] == "match" and fakes.reruns


def test_theFilterProbesCoverEveryTableThePythonReadsInactiveOnesToo(monkeypatch):
    probes, read = [], []
    schemas = {
        "orders": pa.schema([("region", pa.string()), ("revenue", pa.float64())]),
        "archive": pa.schema([("status", pa.string()), ("closed", pa.date32())]),
    }

    def probe(job, sql):
        probes.append(sql)
        if "quantile_disc" in sql:
            return [{"d0": 3, "lo": "2024-01-01", "hi": "2024-06-01"}]
        if sql.startswith("SELECT COUNT"):
            return [{"d0": 3}]
        return [{"v": "Closed" if "archive" in sql else "East", "n": 2}]

    monkeypatch.setattr(conv, "_probe", probe)
    monkeypatch.setattr(conv, "_schemasOf", lambda job, tables: read.append(list(tables)) or {t: schemas[t] for t in tables if t in schemas})
    job = SimpleNamespace(project=PROJECT, tables=frozenset({"orders"}), rerunTables=("orders", "archive"), config={})
    request = _request("x", sql="SELECT region, SUM(revenue) AS s FROM orders GROUP BY region ORDER BY region")
    widget = {"id": "w1", "generatedCode": "a = fetch_data_pl(p, 'orders')\nb = fetch_data_pl(p, 'archive')"}
    sets = conv._filterSets(job, "page-1", widget, request)
    assert read == [["orders", "archive"]]
    assert any('FROM "archive"' in sql for sql in probes)
    assert [{"archive.status": "Closed"}] in sets and [{"archive.closed": {"min": "2024-01-01", "max": "2024-06-01"}}] in sets


def test_theProbeRunsOverTheTablesARefreshReads(monkeypatch):
    calls = []
    monkeypatch.setattr(conv, "renderChartRequest", lambda manager, project, request, tables, **kwargs: calls.append(tables) or {"data": [{"n": 1}]})
    job = SimpleNamespace(project=PROJECT, manager=object(), tables=frozenset({"orders"}), rerunTables=("orders", "archive"))
    assert conv._probe(job, 'SELECT COUNT(*) AS n FROM "archive"') == [{"n": 1}]
    assert calls == [("orders", "archive")]


# Round 6, M1: one side failing under a filter


def _flaky(failures):
    """`filtered` for _Fakes: `failures[form]` is how many times that form's filtered run fails before it works."""
    seen = {"python": 0, "sql": 0}

    def filtered(form, widget, filters):
        seen[form] += 1
        return None if seen[form] <= failures.get(form, 0) else _visible(widget)

    return filtered


@pytest.mark.parametrize("form,side", [("python", "python"), ("sql", "request")])
def test_aTransientOneSidedFailureIsAFailedVerdict(tmp_path, monkeypatch, form, side):
    fakes = _Fakes(monkeypatch, plans={"q": _request("one")}, charts={_sql("one"): SAVED}, filtered=_flaky({form: 9}))
    asked = []
    monkeypatch.setattr(conv, "_whyRerunFailed", lambda job, form_, widget, request, filters: asked.append(form_) or
                        {"cause": "timed out", "transient": True})
    store = _store(_config(_widget("w1", SAVED, query="q")))
    assert _run(tmp_path, store) == 0
    entry = _entries(tmp_path)["w1"]
    assert (entry["verdict"], entry["step"], entry["stage"], entry["transient"]) == ("failed", "filter", "timed out", True)
    assert entry["failedSides"] == {side: "timed out"} and entry["filterIndex"] == 0
    # The pair ran twice (the retry), then the failing form once more on its own to learn why.
    assert len(fakes.reruns) == 4 and asked == [form]


def test_aDeterministicOneSidedFailureStaysADifference(tmp_path, monkeypatch, capsys):
    _Fakes(monkeypatch, plans={"q": _request("one")}, charts={_sql("one"): SAVED}, filtered=_flaky({"sql": 9}))
    monkeypatch.setattr(conv, "_whyRerunFailed", lambda job, form, widget, request, filters: {"cause": "check", "transient": False})
    store = _store(_config(_widget("w1", SAVED, query="q")))
    assert _run(tmp_path, store) == 0
    entry = _entries(tmp_path)["w1"]
    assert (entry["verdict"], entry["field"], entry["filterDetail"]) == ("differ", "filter", "request failed")
    assert entry["failedSides"] == {"request": "check"} and "transient" not in entry
    # Standard output holds counts only.
    assert all(line.split()[0] in {"widgets", "candidates", "match", "differ", "failed", "skipped", "filters", "written", "backup"}
               for line in _stdout(capsys))


def test_aOneSidedFailureThatWorksOnTheRetryIsCompared(tmp_path, monkeypatch):
    fakes = _Fakes(monkeypatch, plans={"q": _request("one")}, charts={_sql("one"): SAVED}, filtered=_flaky({"python": 1}))
    monkeypatch.setattr(conv, "_whyRerunFailed", lambda *args: pytest.fail("no diagnosis after a retry that worked"))
    store = _store(_config(_widget("w1", SAVED, query="q")))
    assert _run(tmp_path, store) == 0
    entry = _entries(tmp_path)["w1"]
    assert (entry["verdict"], entry["filtersCompared"], entry["filterRetries"]) == ("match", 1, 1)
    assert len(fakes.reruns) == 4


def test_aRetryWhereBothFailIsNeverTakenAsBothEmpty(tmp_path, monkeypatch):
    # First try: only the request fails; the retry: both fail. Not the "both empty" case of a filter that empties both.
    calls = {"n": 0}

    def filtered(form, widget, filters):
        calls["n"] += 1
        return _visible(widget) if calls["n"] == 1 else None

    _Fakes(monkeypatch, plans={"q": _request("one")}, charts={_sql("one"): SAVED}, filtered=filtered)
    monkeypatch.setattr(conv, "_whyRerunFailed", lambda job, form, widget, request, filters: {"cause": "error key", "transient": False})
    store = _store(_config(_widget("w1", SAVED, query="q")))
    assert _run(tmp_path, store) == 0
    entry = _entries(tmp_path)["w1"]
    assert (entry["verdict"], entry["filterDetail"]) == ("differ", "both failed")
    assert entry["failedSides"] == {"python": "error key", "request": "error key"}


def _stoppedOutput(text):
    return "partial output\n" + text


@pytest.mark.parametrize("output,cause,transient", [
    ("Execution timed out after 300 seconds.", "timed out", True),
    (_stoppedOutput("Execution timed out after 300 seconds."), "timed out", True),
    ("Concurrency limit reached: Too many running code execution tasks.", "concurrency limit", True),
    ("The run was stopped: the server ran out of memory.", "stopped", True),
    (_stoppedOutput("The run was stopped: it used more than 60 CPU-seconds."), "stopped", True),
    ("Traceback (most recent call last):\n  File \"<run>\", line 1, in <module>\nMemoryError", "MemoryError", True),
    ("Traceback (most recent call last):\n  File \"<run>\", line 1, in <module>\nKeyError: 'x'", "KeyError", False),
    ('{"error": "no such column"}', "error key", False),
    ("not json at all", "not JSON", False),
    ('{"title": "t"}', "ranOnDiagnosis", True),
])
def test_whyThePythonFailedUnderAFilter(monkeypatch, output, cause, transient):
    from utils import codeExecutor

    calls = []
    monkeypatch.setattr(codeExecutor.replManager, "run", lambda code, projectId=None, filters=None: calls.append((code, projectId, filters)) or output)
    job = SimpleNamespace(project=PROJECT, rerunTables=("orders",))
    widget = {"id": "w1", "generatedCode": "```python\nprint(1)\n```"}
    filters = [{"orders.region": "East"}]
    assert conv._whyRerunFailed(job, "python", widget, None, filters) == {"cause": cause, "transient": transient}
    assert calls == [("print(1)", PROJECT, filters)]


def test_aBusySandboxIsATransientPythonFailure(monkeypatch):
    from utils import codeExecutor

    def run(code, projectId=None, filters=None):
        raise SandboxBusyError(BUSY_MESSAGE)

    monkeypatch.setattr(codeExecutor.replManager, "run", run)
    job = SimpleNamespace(project=PROJECT, rerunTables=("orders",))
    assert conv._whyRerunFailed(job, "python", {"generatedCode": "print(1)"}, None, []) == {"cause": "busy", "transient": True}


@pytest.mark.parametrize("error,cause,transient", [
    (ChartFailure("timeout", "The query timed out."), "timeout", True),
    (ChartFailure("run", "The run was stopped: the server ran out of memory."), "stopped", True),
    (SandboxBusyError(BUSY_MESSAGE), "busy", True),
    (ChartFailure("check", "no such table"), "check", False),
    (ChartFailure("build", "bad column"), "build", False),
    (ChartFailure("bind", "Binder Error"), "bind", False),
    (ChartFailure("run", "The query run exited with code 1."), "run", False),
    (None, "ranOnDiagnosis", True),
])
def test_whyTheRequestFailedUnderAFilter(monkeypatch, error, cause, transient):
    from utils import codeExecutor

    calls = []

    def render(manager, project, request, tables, **kwargs):
        calls.append((manager, project, request, tables, kwargs))
        if error is not None:
            raise error
        return {"chartType": "bar"}

    monkeypatch.setattr(conv, "renderChartRequest", render)
    job = SimpleNamespace(project=PROJECT, rerunTables=("orders", "archive"))
    request, filters = _request("one"), [{"orders.region": "East"}]
    assert conv._whyRerunFailed(job, "sql", {"id": "w1"}, request, filters) == {"cause": cause, "transient": transient}
    # The run a refresh makes: the service's manager, the refresh tables, the filters, lenient.
    assert calls == [(codeExecutor.replManager, PROJECT, request, ("orders", "archive"), {"filters": filters, "lenient": True})]


# Round 7, N1: every table the saved Python reads must be known for certain


@pytest.mark.parametrize("code,found", [
    # Passes: string constants, a variable set only from constants, a loop over a literal list or tuple.
    ("a = fetch_data_pl(projectId, 'orders')", ["orders"]),
    ("a = fetch_data(projectId, tableName='orders')\nb = scan_data(projectId, \"stores\")", ["orders", "stores"]),
    ("name = 'archive'\nb = fetch_data_pl(projectId, name)", ["archive"]),
    ("name = 'orders'\nif x:\n    name = 'archive'\nb = fetch_data_pl(projectId, name)", ["archive", "orders"]),
    ("for t in ['orders', 'archive']:\n    fetch_data_pl(projectId, t)", ["archive", "orders"]),
    ("frames = [fetch_data_pl(projectId, t) for t in ('orders', 'stores')]", ["orders", "stores"]),
    ("```python\na = fetch_data_pl(projectId, 'orders')\n```", ["orders"]),
    ("import json\nprint(json.dumps({'title': 'orders'}))", []),
    # Refused: a name the job cannot read for certain.
    ("year = 'ive'\nb = fetch_data_pl(projectId, f'arch{year}')", "unresolvedTable"),
    ("b = fetch_data_pl(projectId, 'arch' + 'ive')", "unresolvedTable"),
    ("b = fetch_data_pl(projectId, ''.join(['arch', 'ive']))", "unresolvedTable"),
    ("b = fetch_data_pl(projectId, '_'.join(parts))", "unresolvedTable"),
    ("name = 'orders'\nname = other()\nb = fetch_data_pl(projectId, name)", "unresolvedTable"),
    ("name = 'orders'\nname += 's'\nb = fetch_data_pl(projectId, name)", "unresolvedTable"),
    ("b = fetch_data_pl(projectId, names[0])", "unresolvedTable"),
    ("b = fetch_data_pl(projectId, config.table)", "unresolvedTable"),
    ("b = fetch_data_pl(projectId, pick())", "unresolvedTable"),
    ("b = fetch_data_pl(projectId, undefined_name)", "unresolvedTable"),
    ("b = fetch_data_pl(projectId)", "unresolvedTable"),
    ("b = fetch_data_pl(*arguments)", "unresolvedTable"),
    ("b = fetch_data_pl(projectId, **options)", "unresolvedTable"),
    ("def load(table):\n    return fetch_data_pl(projectId, table)\nb = load('orders')", "unresolvedTable"),
    ("table = 'orders'\ndef load(table):\n    return fetch_data_pl(projectId, table)", "unresolvedTable"),
    ("for t in tables:\n    fetch_data_pl(projectId, t)", "unresolvedTable"),
    ("for t in ['orders', other]:\n    fetch_data_pl(projectId, t)", "unresolvedTable"),
    # Refused: a call the job cannot follow.
    ("f = fetch_data_pl\nb = f(projectId, 'orders')", "unresolvedTable"),
    ("b = getattr(module, 'fetch_data_pl')(projectId, 'orders')", "unresolvedTable"),
    ("b = helpers.fetch_data_pl(projectId, 'orders')", "unresolvedTable"),
    ("from utils.initMethods import fetch_data_pl as load\nb = load(projectId, 'orders')", "unresolvedTable"),
    ("b = eval(\"fetch_data_pl(projectId, 'orders')\")", "unresolvedTable"),
    # Code that does not parse.
    ("b = fetch_data_pl(projectId, 'orders'", "unparsable"),
])
def test_theTablesThePythonReadsAreKnownForCertain(code, found):
    assert conv._pythonTables(code) == found


@pytest.mark.parametrize("code,field,reason", [
    ("import json\nyear = 'ive'\ndf = fetch_data_pl('" + PROJECT + "', f'arch{year}')\nprint(json.dumps({'title': 't'}))",
     "filter", "unresolvedTable"),
    ("import json\ndf = fetch_data_pl('" + PROJECT + "', 'orders'\nprint(json.dumps({'title': 't'}))", "unparsable", None),
])
def test_aTableNameTheJobCannotReadKeepsThePythonWithoutAModelCall(tmp_path, monkeypatch, code, field, reason):
    fakes = _Fakes(monkeypatch, plans={"q": _request("one")}, charts={_sql("one"): SAVED})
    store = _store(_config(_widget("w1", SAVED, code=code, query="q")))
    assert _run(tmp_path, store) == 0
    entry = _entries(tmp_path)["w1"]
    assert (entry["verdict"], entry["field"], entry.get("reason")) == ("differ", field, reason)
    assert fakes.prompts == [] and fakes.renders == []


def test_aStringConstantThatIsNotATableArgumentIsNotATable(tmp_path, monkeypatch):
    # The old string-literal scan took any constant equal to a table name as a read of that table.
    code = _python("t") + "\nlabel = 'archive'"
    fakes = _Fakes(monkeypatch, plans={"q": _request("one")}, charts={_sql("one"): SAVED})
    store = FakeStore({CONFIG: _bytes(_config(_widget("w1", SAVED, code=code, query="q"))),
                       "metadata.json": json.dumps(INACTIVE_METADATA).encode("utf-8")})
    assert _run(tmp_path, store) == 0
    assert _entries(tmp_path)["w1"]["verdict"] == "match" and fakes.reruns


# Round 7, N2: DuckDB running out of memory is transient


def test_aDuckDBMemoryErrorIsATransientRequestFailure(monkeypatch):
    def render(manager, project, request, tables, **kwargs):
        raise ChartFailure("run", "Out of Memory Error: failed to allocate data of size 64.0 MiB (3.1 GiB/3.2 GiB used)")

    monkeypatch.setattr(conv, "renderChartRequest", render)
    job = SimpleNamespace(project=PROJECT, rerunTables=("orders",))
    assert conv._whyRerunFailed(job, "sql", {"id": "w1"}, _request("one"), []) == {"cause": "memory", "transient": True}


# Round 7, N3: a busy sandbox during the pair runs carries the rerun flag too


def test_aBusySandboxDuringThePairRunsIsTransient(tmp_path, monkeypatch):
    def filtered(form, widget, filters):
        raise SandboxBusyError(BUSY_MESSAGE)

    _Fakes(monkeypatch, plans={"q": _request("one")}, charts={_sql("one"): SAVED}, filtered=filtered)
    store = _store(_config(_widget("w1", SAVED, query="q")))
    assert _run(tmp_path, store) == 0
    entry = _entries(tmp_path)["w1"]
    assert (entry["verdict"], entry["step"], entry["stage"], entry["transient"]) == ("failed", "filter", "busy", True)


def test_anotherErrorDuringThePairRunsIsNotMarkedTransient(tmp_path, monkeypatch):
    def filtered(form, widget, filters):
        raise RuntimeError("launcher broke")

    _Fakes(monkeypatch, plans={"q": _request("one")}, charts={_sql("one"): SAVED}, filtered=filtered)
    store = _store(_config(_widget("w1", SAVED, query="q")))
    assert _run(tmp_path, store) == 0
    entry = _entries(tmp_path)["w1"]
    assert (entry["verdict"], entry["step"], entry["stage"]) == ("failed", "filter", "run") and "transient" not in entry


# Round 8, R1 static layer: code that can reach a reader or a name by reflection


@pytest.mark.parametrize("code", [
    # The reviewer's bypass shapes (re-review 6).
    "x = locals()['fetch_' + 'data_pl'](projectId, 'archive')",
    "t = 'orders'\nlocals()['t'] = 'archive'\nx = fetch_data_pl(projectId, t)",
    "x = (lambda: 0).__globals__['fetch_' + 'data_pl'](projectId, 'archive')",
    "x = (i for i in [0]).gi_frame.f_globals['fetch_' + 'data_pl'](projectId, 'archive')",
    "x = [locals()[k] for k in dir() if k.startswith('fetch_d') and k.endswith('_pl')][0](projectId, 'archive')",
    "exec('fet' + \"ch_data_pl('pid', 'archive')\")",
    "m = __import__('utils.init' + 'Methods')",
    "x = globals()['fetch_' + 'data_pl'](projectId, 'archive')",
    # Every other name the ruling lists.
    "x = vars()['fetch_' + 'data_pl'](projectId, 'archive')",
    "setattr(holder, 'table', 'archive')\nx = fetch_data_pl(projectId, 'orders')",
    "delattr(holder, 'table')",
    "x = getattr(holder, 'fetch_' + 'data_pl')(projectId, 'archive')",
    "code = compile(source, 'run', 'exec')",
    "x = eval(source)",
    "b = __builtins__",
    "import builtins\nx = builtins.getattr(holder, name)",
    "from builtins import getattr as reach\nx = reach(holder, name)",
    # Any attribute starting with two underscores, and the frame attributes.
    "x = df.__class__",
    "x = holder.__dict__[name]",
    "import sys\nx = sys._getframe(0).f_back.f_locals[name]",
    "x = frame.f_builtins",
    "x = error.__traceback__",
    "x = trace.tb_frame",
    "x = trace.tb_next",
    "x = coroutine.cr_frame",
    "x = generator.ag_frame",
    # Beyond the ruling: the same reach through the standard library's own helpers, and the launcher's module.
    "import operator\nx = operator.attrgetter('fetch_' + 'data_pl')(holder)",
    "from operator import methodcaller\nx = methodcaller(name)(holder)",
    "import inspect\nx = dict(inspect.getmembers(holder))",
    "import sys\nx = sys.modules[name]",
    "import __main__",
    # A pandas or polars expression that is not a string constant.
    "df = fetch_data(projectId, 'orders')\nx = df.query(condition)",
    "df = fetch_data(projectId, 'orders')\nx = df.query(f'revenue > {limit}')",
    "df = fetch_data(projectId, 'orders')\nx = df.eval('rev' + 'enue * 2')",
    "df = fetch_data(projectId, 'orders')\nx = df.eval(expr=expression)",
    "df = fetch_data(projectId, 'orders')\nx = df.query(**options)",
    "df = fetch_data(projectId, 'orders')\nx = df.query()",
    "df = fetch_data(projectId, 'orders')\nask = df.query\nx = ask('revenue > 1')",
    "import pandas as pd\nx = pd.eval(expression)",
])
def test_codeThatReachesByReflectionIsRefused(code):
    assert conv._pythonTables(code) == "reflection"


@pytest.mark.parametrize("code,found", [
    ("df = fetch_data(projectId, 'orders')\nx = df.query('revenue > 1')", ["orders"]),
    ("df = fetch_data(projectId, 'orders')\nx = df.eval(expr='revenue * 2')", ["orders"]),
    ("import re\npattern = re.compile('[0-9]+')\ndf = fetch_data_pl(projectId, 'orders')", ["orders"]),
    ("df = fetch_data_pl(projectId, 'orders')\nlabels = sorted(df['region'].unique())", ["orders"]),
])
def test_ordinaryCodeIsNotTakenForReflection(code, found):
    assert conv._pythonTables(code) == found


def test_reflectionKeepsThePythonWithoutAModelCall(tmp_path, monkeypatch):
    code = (f"import json\nt = 'orders'\nlocals()['t'] = 'archive'\ndf = fetch_data_pl('{PROJECT}', t)\n"
            "print(json.dumps({'title': 't'}))")
    fakes = _Fakes(monkeypatch, plans={"q": _request("one")}, charts={_sql("one"): SAVED})
    store = _store(_config(_widget("w1", SAVED, code=code, query="q")))
    assert _run(tmp_path, store) == 0
    entry = _entries(tmp_path)["w1"]
    assert (entry["verdict"], entry["field"], entry["reason"], entry["reasonDetail"]) == (
        "differ", "filter", "unresolvedTable", "reflection")
    assert fakes.prompts == [] and fakes.renders == []


# Round 8, R1 dynamic layer: every table the parent serves during the job's runs


def test_theServeHookRecordsEveryTableNameAndPutsTheOriginalBack(tmp_path, monkeypatch):
    monkeypatch.setattr(sandboxRunner, "spool_table", _emptySpool)
    original = sandboxRunner.serveTables
    requests = io.BytesIO(b'"orders"\n"archive"\n{"table": "stores"}\nnot json\n"orders"\n')
    replies = io.BytesIO()
    with conv._servedTables() as served:
        assert sandboxRunner.serveTables is not original
        sandboxRunner.serveTables(PROJECT, requests, replies, str(tmp_path), threading.Event())
    assert served == {"orders", "archive"}
    assert sandboxRunner.serveTables is original
    # The original still answered every request.
    answers = [json.loads(line) for line in replies.getvalue().splitlines()]
    assert ["file" in answer for answer in answers] == [True, True, False, False, True]


def test_theServeHookIsPutBackAfterAnException():
    original = sandboxRunner.serveTables
    with pytest.raises(RuntimeError):
        with conv._servedTables():
            raise RuntimeError("the run broke")
    assert sandboxRunner.serveTables is original


def test_theServeHookIsInstalledOnlyForTheJobsOwnRuns(tmp_path, monkeypatch):
    original = sandboxRunner.serveTables
    seen = []
    fakes = _Fakes(monkeypatch, plans={"q": _request("one")}, charts={_sql("one"): SAVED})
    invoke, render, rerun = conv._Engine.invoke, conv._renderWithResult, conv._rerunUnderFilter

    def watchedInvoke(self, *args):
        seen.append(("model", sandboxRunner.serveTables is original))
        return invoke(self, *args)

    def watchedRender(*args):
        seen.append(("render", sandboxRunner.serveTables is original))
        return render(*args)

    def watchedRerun(*args):
        seen.append(("rerun", sandboxRunner.serveTables is original))
        return rerun(*args)

    monkeypatch.setattr(conv._Engine, "invoke", watchedInvoke)
    monkeypatch.setattr(conv, "_renderWithResult", watchedRender)
    monkeypatch.setattr(conv, "_rerunUnderFilter", watchedRerun)
    store = _store(_config(_widget("w1", SAVED, query="q")))
    assert _run(tmp_path, store) == 0
    assert _entries(tmp_path)["w1"]["verdict"] == "match"
    assert seen == [("model", True), ("render", False), ("rerun", False), ("rerun", False)]
    assert sandboxRunner.serveTables is original and fakes.prompts == ["q"]


def test_servedTablesThatAreTheResolvedTablesPass(tmp_path, monkeypatch):
    fakes = _Fakes(monkeypatch, plans={"q": _request("one")}, charts={_sql("one"): SAVED},
                   served=lambda form, phase: ["orders", "orders"], folder=tmp_path)
    store = _store(_config(_widget("w1", SAVED, query="q")))
    assert _run(tmp_path, store) == 0
    entry = _entries(tmp_path)["w1"]
    assert entry["verdict"] == "match" and "reasonDetail" not in entry
    assert [form for form, _, _ in fakes.reruns] == ["python", "sql"]


@pytest.mark.parametrize("form,phase,sides", [
    ("sql", "render", None),
    ("python", "rerun", ["python"]),
    ("sql", "rerun", ["request"]),
])
def test_aRunServedATableTheJobDidNotResolveIsRefused(tmp_path, monkeypatch, form, phase, sides):
    def served(runForm, runPhase):
        return ["orders", "archive"] if (runForm, runPhase) == (form, phase) else ["orders"]

    fakes = _Fakes(monkeypatch, plans={"q": _request("one")}, charts={_sql("one"): SAVED}, served=served,
                   folder=tmp_path)
    store = FakeStore({CONFIG: _bytes(_config(_widget("w1", SAVED, query="q"))),
                       "metadata.json": json.dumps(INACTIVE_METADATA).encode("utf-8")})
    assert _run(tmp_path, store) == 0
    entry = _entries(tmp_path)["w1"]
    assert (entry["verdict"], entry["field"], entry["reason"], entry["reasonDetail"]) == (
        "differ", "filter", "unresolvedTable", "servedOtherTable")
    assert entry.get("servedSides") == sides
    if phase == "render":
        assert fakes.reruns == []
    else:
        assert entry["filterIndex"] == 0
    # The names stay out of the report.
    assert "archive" not in json.dumps(entry)


def test_aServedOtherTableIsRefusedEvenWhenTheRunFailed(tmp_path, monkeypatch):
    def filtered(form, widget, filters):
        return None if form == "python" else _visible(widget)

    _Fakes(monkeypatch, plans={"q": _request("one")}, charts={_sql("one"): SAVED}, filtered=filtered,
           served=lambda form, phase: ["orders", "archive"] if form == "python" and phase == "rerun" else ["orders"],
           folder=tmp_path)
    store = _store(_config(_widget("w1", SAVED, query="q")))
    assert _run(tmp_path, store) == 0
    entry = _entries(tmp_path)["w1"]
    assert (entry["verdict"], entry["reason"], entry["reasonDetail"]) == (
        "differ", "unresolvedTable", "servedOtherTable")


def test_theServeHookIsPutBackWhenARerunRaises(tmp_path, monkeypatch):
    original = sandboxRunner.serveTables

    def filtered(form, widget, filters):
        raise RuntimeError("launcher broke")

    _Fakes(monkeypatch, plans={"q": _request("one")}, charts={_sql("one"): SAVED}, filtered=filtered,
           served=lambda form, phase: ["orders"], folder=tmp_path)
    store = _store(_config(_widget("w1", SAVED, query="q")))
    assert _run(tmp_path, store) == 0
    assert _entries(tmp_path)["w1"]["verdict"] == "failed"
    assert sandboxRunner.serveTables is original


# The strict comparison


def _table(rows, columns=None):
    chart = {"chartType": "table", "title": "t", "data": rows}
    if columns is not None:
        chart["columns"] = columns
    return chart


def _pivot(data):
    return {"chartType": "pivot", "title": "t", "data": data}


def _card(value, label="Orders"):
    return {"chartType": "card", "title": "t", "label": label, "data": value}


def _geo(points):
    return {"chartType": "geoMap", "title": "t", "map": {"mapType": "scatterMap", "data": {"points": points}}}


POINT_A = {"id": "0", "lat": 1.5, "long": 2.5, "label": "A"}
POINT_B = {"id": "1", "lat": 3.5, "long": 4.5, "label": "B"}


@pytest.mark.parametrize("saved,new,field", [
    (SAVED, SAVED, None),
    (SAVED, {**SAVED, "title": "other"}, None),
    (SAVED, _bar(["East", "North"], [10.5 * (1 + 5e-10), 20]), None),
    (SAVED, _bar(["East", "North"], [10.5 * (1 + 1e-8), 20]), "data.datasets[0].data[0]"),
    (_bar(["a"], [20]), _bar(["a"], [20.0]), None),
    (_bar(["a"], [20]), _bar(["a"], [20.000000001]), "data.datasets[0].data[0]"),
    (_bar(["a"], [1]), _bar(["a"], [True]), "data.datasets[0].data[0]"),
    (_bar(["a"], [True]), _bar(["a"], [True]), None),
    (_bar(["a"], [None]), _bar(["a"], [0]), "data.datasets[0].data[0]"),
    (_bar(["a"], [math.nan]), _bar(["a"], [math.nan]), "data.datasets[0].data[0]"),
    (_bar(["2024"], [1]), _bar([2024], [1]), "data.labels[0]"),
    (SAVED, _bar(["East", "North", "South"], [10.5, 20, 1]), "data.labels"),
    (SAVED, {**SAVED, "chartType": "line"}, "chartType"),
    (SAVED, {**SAVED, "yLabels": None}, "yLabels"),
    ({**SAVED, "label": None}, SAVED, None),
    ({**SAVED, "map": None, "columns": None}, SAVED, None),
    (SAVED, {**SAVED, "label": "x"}, "label"),
    (SAVED, {**SAVED, "stacked": True}, "stacked"),
    ({**SAVED, "stacked": True}, {**SAVED, "stacked": True}, None),
    (SAVED, {**SAVED, "colors": ["red"]}, None),
    ({**SAVED, "data": {**SAVED["data"], "datasets": [{"label": "Total Revenue", "data": [10.5, 20], "backgroundColor": "red"}]}},
     SAVED, "data.datasets[0]"),
    ({"chartType": "bar", "title": "t", "data": {"labels": ["a"], "datasets": [{"label": "x", "data": [1]}, {"label": "y", "data": [2]}]}},
     {"chartType": "bar", "title": "t", "data": {"labels": ["a"], "datasets": [{"label": "y", "data": [2]}, {"label": "x", "data": [1]}]}},
     "data.datasets[0].label"),
    (_table([{"a": 1, "b": "x"}, {"a": 2, "b": "y"}]), _table([{"a": 1, "b": "x"}, {"a": 2, "b": "y"}], ["a", "b"]), None),
    (_table([{"a": 1, "b": "x"}, {"a": 2, "b": "y"}]), _table([{"a": 2, "b": "y"}, {"a": 1, "b": "x"}], ["a", "b"]), "data[0].a"),
    (_table([{"a": 1, "b": "x"}]), _table([{"b": "x", "a": 1}], ["b", "a"]), "columns[0]"),
    (_table([{"a": 1, "b": "x"}]), _table([{"a": 1, "c": "x"}], ["a", "c"]), "columns[1]"),
    (_table([{"a": 1, "b": "x"}], ["a", "b"]), _table([{"a": 1, "b": "x"}], ["a", "b"]), None),
    (_table([]), _table([], []), None),
    (_pivot({"c1": {"r1": 1, "r2": 2}}), _pivot({"c1": {"r1": 1, "r2": 2}}), None),
    (_pivot({"c1": {"r1": 1, "r2": 2}}), _pivot({"c1": {"r2": 2, "r1": 1}}), "data.c1"),
    (_pivot({"c1": {"r1": 1}, "c2": {"r1": 2}}), _pivot({"c2": {"r1": 2}, "c1": {"r1": 1}}), "data"),
    (_card(36.0), _card(36), None),
    (_card(36.46), _card(36.456), "data"),
    (_card(36), _card(36, label="Orders placed"), "label"),
    (_card("true"), _card(True), "data"),
    (_geo([POINT_A, POINT_B]), _geo([POINT_A, POINT_B]), None),
    (_geo([POINT_A, POINT_B]), _geo([POINT_B, POINT_A]), "map.data.points[0].id"),
    (_geo([{k: POINT_A[k] for k in ("lat", "long", "label", "id")}]), _geo([POINT_A]), None),
    (_geo([{**POINT_A, "label": ""}]), _geo([{**POINT_A, "label": "1.5, 2.5"}]), None),
    (_geo([{**POINT_A, "properties": {"city": "A"}}]), _geo([POINT_A]), "map.data.points[0]"),
])
def test_theStrictComparison(saved, new, field):
    assert conv.visibleDifference(saved, new) == field


def test_aMatchNeedsCompareChartsToo(monkeypatch):
    monkeypatch.setattr(conv, "compareCharts", lambda a, b, relTol: "differ")
    assert conv.verdictOf(SAVED, SAVED) == ("differ", "compareCharts")
    monkeypatch.undo()
    assert conv.verdictOf(SAVED, SAVED) == ("match", None)


def test_compareChartsIsCalledWithTheStrictTolerance(monkeypatch):
    calls = []
    monkeypatch.setattr(conv, "compareCharts", lambda a, b, relTol: calls.append(relTol) or "match")
    conv.verdictOf(SAVED, SAVED)
    assert calls == [1e-9]


# Usage


@pytest.mark.parametrize("argv", [
    [],
    ["--project", PROJECT],
    ["--project", "../other", "--out", "{out}"],
    ["--project", PROJECT, "--out", "{missing}"],
    ["--project", PROJECT, "--out", "{out}", "--model-stub", "{badStub}"],
    ["--project", PROJECT, "--out", "{out}", "--model-stub", "{noStub}"],
])
def test_usageErrorsExitTwoAndTouchNothing(tmp_path, monkeypatch, argv):
    _Fakes(monkeypatch)
    bad = tmp_path / "bad.jsonl"
    bad.write_text("not json\n", encoding="utf-8")
    paths = {"out": str(tmp_path / "report.json"), "missing": str(tmp_path / "no" / "report.json"),
             "badStub": str(bad), "noStub": str(tmp_path / "absent.jsonl")}
    store = _store(_config(_widget("w1", SAVED, query="q")))
    assert conv.main([arg.format(**paths) for arg in argv], store=store) == 2
    assert store.log == []


def test_stdoutCarriesNoDataValues(tmp_path, monkeypatch, capsys):
    secret = "Secret Region"
    request = _request("s", sql=f"SELECT region, revenue FROM orders WHERE region = '{secret}' ORDER BY region")
    _Fakes(monkeypatch, plans={f"q {secret}": request}, charts={request.sql: _bar([secret], [1])},
           filterSets=[[{"orders.region": secret}]])
    store = _store(_config(_widget("w1", _bar([secret], [2]), query=f"q {secret}")))
    assert _run(tmp_path, store, "--write") == 0
    out = capsys.readouterr()
    assert secret not in out.out and secret not in out.err and "orders" not in out.out


# The real sandbox, on the synthetic chart evaluation tables


def _stubFor(tmp_path, replies: dict[str, str]) -> Path:
    """A model stub keyed by widget id, holding the recorded replies of the chart evaluation cases."""
    recorded = {json.loads(line)["id"]: json.loads(line) for line in STUB.read_text(encoding="utf-8").splitlines() if line.strip()}
    path = tmp_path / "stub.jsonl"
    path.write_text("".join(json.dumps({**recorded[case], "id": widgetId}) + "\n" for widgetId, case in replies.items()), encoding="utf-8")
    return path


BAR_SAVED = {
    "chartType": "bar", "title": "Revenue by region (saved)", "label": None, "xLabels": "Region", "yLabels": "Total Revenue",
    "data": {"labels": ["East", "North", "South", "West"], "datasets": [{"label": "Total Revenue", "data": [1407.75, 1070.25, 993.0, 1636.5]}]},
}
CARD_SAVED = {"chartType": "card", "title": "Orders", "label": "Orders placed", "xLabels": None, "yLabels": None, "data": 36.0}
# Saved Python that really runs in the sandbox, as a model wrote it.
BAR_PYTHON = (
    "import json\n"
    f"df = fetch_data_pl('{PROJECT}', 'orders')\n"
    "g = df.group_by('region').agg(pl.col('revenue').sum().alias('total')).sort('region')\n"
    "print(json.dumps({'chartType': 'bar', 'title': 'Revenue by region (saved)', 'xLabels': 'Region', 'yLabels': 'Total Revenue',\n"
    "    'data': {'labels': g['region'].to_list(), 'datasets': [{'label': 'Total Revenue', 'data': g['total'].to_list()}]}}))\n"
)
# The same chart unfiltered, but every region is always listed: under a region filter it shows zeros the SQL leaves out.
HARDCODED_PYTHON = (
    "import json\n"
    f"df = fetch_data_pl('{PROJECT}', 'orders')\n"
    "sums = dict(zip(*df.group_by('region').agg(pl.col('revenue').sum()).to_dict(as_series=False).values()))\n"
    "labels = ['East', 'North', 'South', 'West']\n"
    "print(json.dumps({'chartType': 'bar', 'title': 'Revenue by region (saved)', 'xLabels': 'Region', 'yLabels': 'Total Revenue',\n"
    "    'data': {'labels': labels, 'datasets': [{'label': 'Total Revenue', 'data': [sums.get(label, 0) for label in labels]}]}}))\n"
)
CARD_PYTHON = (
    "import json\n"
    f"print(json.dumps({{'chartType': 'card', 'title': 'Orders', 'label': 'Orders placed', 'data': fetch_data_pl('{PROJECT}', 'orders').height}}))\n"
)


def _syntheticStore(*names):
    files = {"metadata.json": (DATA / PROJECT / "metadata.json").read_bytes()}
    wrong = copy.deepcopy(BAR_SAVED)
    wrong["data"]["datasets"][0]["data"][3] = 1636.0
    widgets = {
        "w-bar": _widget("w-bar", BAR_SAVED, code=BAR_PYTHON, query="Bar chart of total revenue by region"),
        "w-card": _widget("w-card", CARD_SAVED, code=CARD_PYTHON, query="How many orders were placed?"),
        "w-wrong": _widget("w-wrong", wrong, code=BAR_PYTHON, query="Bar chart of total revenue by region"),
        "w-hardcoded": _widget("w-hardcoded", BAR_SAVED, code=HARDCODED_PYTHON, query="Bar chart of total revenue by region"),
        "w-panel": _widget("w-panel", BAR_SAVED, code=PANEL),
        "w-failed": _widget("w-failed", CARD_SAVED, code="# Failed to generate code for: q\n# Error: boom"),
    }
    config = _config(*[widgets[name] for name in names])
    files[CONFIG] = _bytes(config)
    return FakeStore(files), config


@pytest.fixture
def synthetic(monkeypatch):
    monkeypatch.setenv("CHART_EVAL_STORAGE_KEY", FIXTURE_KEY)
    monkeypatch.setattr(conv, "_utcNow", lambda: NOW)
    with chartEval._environment(True, str(DATA)):
        yield


def test_endToEndDryRunOnTheSyntheticTables(tmp_path, synthetic, capsys, monkeypatch):
    # R1: what the parent really served during each of the job's runs, recorded through the job's own hook.
    recorded = []
    hook = conv._servedTables

    @contextlib.contextmanager
    def watched():
        with hook() as served:
            yield served
        recorded.append(set(served))

    monkeypatch.setattr(conv, "_servedTables", watched)
    store, _ = _syntheticStore("w-bar", "w-wrong", "w-hardcoded", "w-panel", "w-failed")
    before = dict(store.files)
    stub = _stubFor(tmp_path, {"w-bar": "bar-region", "w-wrong": "bar-region", "w-hardcoded": "bar-region"})
    assert _run(tmp_path, store, "--model-stub", str(stub)) == 0
    assert store.writes() == [] and store.files == before
    report = _report(tmp_path)
    assert _verdicts(report) == {"w-bar": "match", "w-wrong": "differ", "w-hardcoded": "differ", "w-panel": "skipped", "w-failed": "skipped"}
    entries = {entry["widgetId"]: entry for entry in report["widgets"]}
    assert entries["w-wrong"]["field"] == "data.datasets[0].data[3]"
    assert entries["w-bar"]["chartRequest"]["title"] == "Revenue by region (saved)"
    # The saved Python and the request agreed under a region filter and a date-range filter, both made from the data.
    assert entries["w-bar"]["filtersChecked"] == 2
    assert [list(filters[0]) for filters in entries["w-bar"]["filters"]] == [["orders.region"], ["orders.order_date"]]
    # The hard-coded label list agrees unfiltered and differs once a filter removes regions.
    assert (entries["w-hardcoded"]["field"], entries["w-hardcoded"]["filterIndex"]) == ("filter", 0)
    assert _stdout(capsys) == ["widgets 5", "candidates 3", "match 1", "differ 2", "failed 0", "skipped 2",
                               "filters 3", "written 0", "backup none"]
    # Every run served exactly the tables the job resolved: `orders`, for the saved Python and for the request alike.
    # Three renders, then a Python and a request re-run per filter set: two sets for w-bar, one for w-hardcoded.
    assert len(recorded) == 3 + 2 * 3 and all(served == {"orders"} for served in recorded)


def test_endToEndWriteOnTheSyntheticTables(tmp_path, synthetic):
    store, config = _syntheticStore("w-bar", "w-card", "w-panel")
    stub = _stubFor(tmp_path, {"w-bar": "bar-region", "w-card": "card-order-count"})
    assert _run(tmp_path, store, "--write", "--model-stub", str(stub)) == 0
    assert store.files[BACKUP] == _bytes(config)
    after = json.loads(store.files[CONFIG])
    assert _changedGeneratedCode(config, after) == {"w-bar", "w-card"}
    converted = {widget["id"]: decodeGeneratedCode(widget["generatedCode"]) for widget in after["page-1"]["widgets"] if widget["id"] in ("w-bar", "w-card")}
    assert converted["w-bar"].title == "Revenue by region (saved)" and converted["w-card"].chartType == "card"
    assert _report(tmp_path)["outcome"] == "written"


# The client's export shape: what only the Panel's export gave a saved widget


PALETTE = {"backgroundColor": "rgba(1, 2, 3, 0.7)", "borderColor": "rgba(1, 2, 3, 1)"}


def _exported(chart: dict) -> dict:
    """`chart` as the client exports it from the Panel: axis labels as lists, its palette on every dataset."""
    exported = copy.deepcopy(chart)
    for axis in ("xLabels", "yLabels"):
        if isinstance(exported.get(axis), str):
            exported[axis] = [exported[axis]]
    for dataset in exported["data"]["datasets"]:
        dataset.update(PALETTE)
    return exported


def test_theClientsExportShapeIsNotADifference():
    saved = _exported(SAVED)
    assert conv.savedVerdict(saved, SAVED) == ("match", None)
    # Between the two forms' own re-runs nothing is set aside: a colour the Python prints comes back on every re-run.
    assert conv.verdictOf(saved, SAVED) == ("differ", "xLabels")
    assert saved == _exported(SAVED)  # the saved widget itself is never changed


def test_aSliceChartsExportedPaletteIsNotADifference():
    pie = {"chartType": "pie", "title": "t", "data": {"labels": ["a", "b"], "datasets": [{"label": "Share", "data": [1, 2]}]}}
    saved = copy.deepcopy(pie)
    saved["data"]["datasets"][0].update(backgroundColor=["rgba(1, 2, 3, 0.7)", "rgba(4, 5, 6, 0.7)"], borderColor=["rgba(1, 2, 3, 1)", "rgba(4, 5, 6, 1)"])
    assert conv.savedVerdict(saved, pie) == ("match", None)


def _savedWith(**changes) -> dict:
    saved = _exported(SAVED)
    saved.update(changes)
    return saved


def _savedDataset(**keys) -> dict:
    saved = _exported(SAVED)
    saved["data"]["datasets"][0].update(keys)
    return saved


@pytest.mark.parametrize("saved, field", [
    (_savedWith(xLabels=["Region", "Area"]), "xLabels"),
    (_savedWith(xLabels=["Area"]), "xLabels"),
    (_savedWith(xLabels=[]), "xLabels"),
    (_savedWith(xLabels=[""]), "xLabels"),
    (_savedWith(yLabels=[7]), "yLabels"),
    (_savedWith(yLabels=[["Total Revenue"]]), "yLabels"),
    (_savedDataset(borderWidth=2), "data.datasets[0]"),
    (_savedDataset(data=[10.5, 21]), "data.datasets[0].data[1]"),
], ids=["twoLabels", "anotherLabel", "noLabel", "emptyLabel", "aNumberLabel", "aNestedLabel", "anotherStyleKey", "anotherValue"])
def test_anythingElseInAnExportedWidgetStillDiffers(saved, field):
    assert conv.savedVerdict(saved, SAVED) == ("differ", field)


def test_aLabelListOnTheNewChartIsNotSetAside():
    """Only the saved side has an export shape: a request's chart with a list label is a different chart."""
    assert conv.savedVerdict(SAVED, _savedWith()) == ("differ", "xLabels")


def _card(data) -> dict:
    return {"chartType": "card", "title": "Orders", "label": "Orders placed", "data": data}


@pytest.mark.parametrize("text, value", [("36", 36), ("36", 36.0), ("-3", -3), ("0", 0), ("12.5", 12.5), ("1e+21", 1e21)])
def test_aCardExportedAsTheTextOfItsNumberIsNotADifference(text, value):
    """Before the card check at export, a card was saved as the client's `String(value)`; a re-run of either form gives the number."""
    assert conv.savedVerdict(_card(text), _card(value)) == ("match", None)
    assert conv.verdictOf(_card(text), _card(value))[0] == "differ"


@pytest.mark.parametrize("text, value", [
    ("36", 37), ("036", 36), ("36.0", 36), (" 36", 36), ("3.6e1", 36), ("abc", 36), ("", 0), ("true", True), ("1", True), ("nan", float("nan")),
    ("36", "36.0"), ("36", None), ("36", [36]),
])
def test_aCardWhoseTextIsNotItsNumberStillDiffers(text, value):
    assert conv.savedVerdict(_card(text), _card(value)) == ("differ", "data")


def test_aCardSavedAsTextWhoseQueryGivesTheSameTextMatches():
    assert conv.savedVerdict(_card("2024"), _card("2024")) == ("match", None)


def test_onlyACardsTextIsReadAsANumber():
    table = {"chartType": "table", "title": "t", "columns": ["n"], "data": "36"}
    assert conv.savedVerdict(table, {**table, "data": 36})[0] == "differ"


def _exportedJob(tmp_path, monkeypatch, filtered=None):
    request = _request("one")
    _Fakes(monkeypatch, plans={"Revenue by region": request}, charts={_sql("one"): SAVED}, filtered=filtered or (lambda form, widget, filters: SAVED))
    store = _store(_config(_widget("w1", _exported(SAVED), query="Revenue by region")))
    assert _run(tmp_path, store) == 0
    return _report(tmp_path)["widgets"][0]


def test_aWidgetInTheClientsExportShapeConverts(tmp_path, monkeypatch):
    """A widget exported from the Panel and never refreshed is the usual saved widget, so it must be able to match."""
    entry = _exportedJob(tmp_path, monkeypatch)
    assert entry["verdict"] == "match" and entry["filtersChecked"] == 1


def test_coloursTheSavedPythonPrintsAreCaughtByTheFilterCheck(tmp_path, monkeypatch):
    """The saved widget's colours are set aside as the client's, so the two forms' own re-runs decide: the Python's
    colours come back on every re-run and the request has none."""
    coloured = copy.deepcopy(SAVED)
    coloured["data"]["datasets"][0].update(PALETTE)
    entry = _exportedJob(tmp_path, monkeypatch, filtered=lambda form, widget, filters: coloured if form == "python" else SAVED)
    assert (entry["verdict"], entry["field"], entry["filterDetail"]) == ("differ", "filter", "data.datasets[0]")


# The rollback rule: a write is the point after which older code must not be deployed again


def test_aWriteWithoutTheRollbackRuleAcceptedReadsNothing(tmp_path, monkeypatch, capsys):
    """Code from before the dashboard could re-run a chart request empties a converted widget and saves it back
    rewritten, so the operator has to say that such code will not be deployed again."""
    fakes = _Fakes(monkeypatch, plans={"q": _request("one")}, charts={_sql("one"): SAVED})
    store = _store(_config(_widget("w1", SAVED, query="q")))

    assert conv.main(["--project", PROJECT, "--out", str(tmp_path / "report.json"), "--write"], store=store) == 2

    assert store.log == [] and fakes.prompts == [] and not (tmp_path / "report.json").exists()
    error = capsys.readouterr().err
    assert "--accept-rollback-rule" in error and "CHART_ENGINE=off" in error


def test_theRollbackRuleIsOnlyAcceptedForAWrite(tmp_path, monkeypatch, capsys):
    _Fakes(monkeypatch, plans={"q": _request("one")}, charts={_sql("one"): SAVED})
    store = _store(_config(_widget("w1", SAVED, query="q")))

    assert conv.main(["--project", PROJECT, "--out", str(tmp_path / "report.json"), "--accept-rollback-rule"], store=store) == 2

    assert store.log == [] and "--write" in capsys.readouterr().err


def test_anAcceptedWriteSaysSoInTheReport(tmp_path, monkeypatch):
    _Fakes(monkeypatch, plans={"q": _request("one")}, charts={_sql("one"): SAVED})
    store = _store(_config(_widget("w1", SAVED, query="q")))

    assert _run(tmp_path, store, "--write") == 0
    assert _report(tmp_path)["rollbackRuleAccepted"] is True
    assert _run(tmp_path, store) == 0
    assert _report(tmp_path)["rollbackRuleAccepted"] is False
