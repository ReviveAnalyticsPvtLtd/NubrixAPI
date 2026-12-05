"""
dashboardService.py

This module provides the DashboardService class, which encapsulates business logic for managing dashboards, pages, widgets, and data retrieval for NubrixAI projects. It interacts with the Supabase client and manages dashboard configurations and widget data in storage.
"""

__version__ = "1.0.0"
__author__ = "Rauhan Ahmed Siddiqui"
__all__ = ["dashboardService"] 


from collections import Counter
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from api.commons import updateProjectModifiedAt
from utils.exceptionHandler import CustomException
from utils.storageListing import listProjectFiles
from utils.codeExecutor import REPLManager, replManager, _remove_code_fences
from utils.sandboxSlots import BUSY_CODE, BUSY_MESSAGE, isBusy
from sqlalchemy import URL, create_engine
from utils.projectStorage import StorageObjectNotFound, readJson, readTableBytes
from utils.storedTables import decodeStoredTable, tableReadException, tableWriteException, writeStoredTableToPath
from utils.logger import logger
from utils.dashboardLock import DashboardBusyError, dashboardConfigLock
from utils.mapPointLabels import ensureScatterMapPointLabels
from api.commons import client
from nubrix.components.cardText import formatCardValue, isCardText
from nubrix.components.chartBuilder import emptyChart
from nubrix.components.chartEngine import renderChartRequest
from nubrix.components.chartRequest import decodeGeneratedCode
from nubrix.components.sqlCheck import _foldName
from api.models import (
    DeleteDashboardElement,
    CopyWidget,
    ExportToDashboard,
    EditWidgetPosition,
    CreatePage,
    GetData
)
import builtins
import pandas as pd
import tempfile
import uuid
import json
import os
import io
import re
from math import isfinite

_CHART_KEYS = ("chartType", "title", "xLabels", "yLabels", "label", "data", "map", "columns")
FAILED_CODE_PREFIX = "# Failed to generate code"
# Exactly the text JavaScript's `String(number)` gives for a finite number: no leading zeros, no trailing fraction
# zeros, an exponent only as `d[.ddd]e+N` / `e-N`, and never "-0". Only a card exported as such text is run at export
# to learn whether its query gives that number; any other text was never a number the user saw, and is kept.
_NUMBER_TEXT = re.compile(r"(?!-0(?![.e]))-?(?:(?:0|[1-9][0-9]*)(?:\.[0-9]*[1-9])?|[1-9](?:\.[0-9]*[1-9])?e[+-][1-9][0-9]*)")
# The card check at export runs like a Panel chart run (the reporting workflows give each 35 s) and never waits for
# a slot, so an export takes at most about that long, and a busy sandbox just keeps the exported text.
cardCheckManager = REPLManager(timeoutSeconds=35)


class _RerunFailure(Exception):
    """A saved Python widget's run did not return a chart. `kind` is safe to log: it never holds output text."""

    def __init__(self, kind: str) -> None:
        super().__init__(kind)
        self.kind = kind


_EXCEPTION_SUFFIXES = ("Error", "Exception", "Warning", "Exit", "Interrupt")


def _exceptionClass(traceback: str) -> str:
    """
    The exception class of a Python traceback, or "unknown exception". Never any message text.

    The exception line is the first line without leading whitespace after the last `  File "` frame line (source
    and caret lines are indented); the message may continue on later lines, which can hold data values. The dotted
    name at its start counts only when `:` or the end of the line follows it, and it looks like an exception class.
    """
    lines = traceback.splitlines()
    frames = [index for index, line in enumerate(lines) if line.startswith('  File "')]
    if not frames:
        return "unknown exception"
    for line in lines[frames[-1] + 1:]:
        if not line or line[0].isspace():
            continue
        match = re.match(r"([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)(?::|$)", line.rstrip())
        if match is None:
            return "unknown exception"
        name = match.group(1)
        last = name.rsplit(".", 1)[-1]
        builtin = getattr(builtins, last, None) if "." not in name else None
        if last.endswith(_EXCEPTION_SUFFIXES) or (isinstance(builtin, type) and issubclass(builtin, BaseException)):
            return name
        return "unknown exception"
    return "unknown exception"


def _metadataTableNames(metadata: dict) -> tuple[str, ...]:
    """
    Every table in a project's metadata.json, active or inactive: each key not starting with `_` whose value is a
    table entry (a dict). `isActive` is ignored on purpose: a saved widget re-runs on any table the project has,
    as a saved Python widget does. Only new chart generation is limited to active tables.

    The order is fixed: the active tables in metadata order, then the inactive ones in metadata order. The SQL check
    keeps the first name it is given for each case-folded name (DuckDB names ignore case), so a name that matches an
    active and an inactive table resolves to the active one, the same on every worker.
    """
    tables = [
        (name, entry) for name, entry in metadata.items()
        if isinstance(name, str) and not name.startswith("_") and isinstance(entry, dict)
    ]
    active = [name for name, entry in tables if entry.get("isActive", True) is not False]
    inactive = [name for name, entry in tables if entry.get("isActive", True) is False]
    return tuple(active + inactive)


def _storedTableNames(files: list[dict]) -> tuple[str, ...]:
    """
    The tables stored in a project folder: the name of each `<table>.parquet` file, the files a Python widget reads,
    sorted.

    Names that differ only in case (folded as the SQL check and DuckDB fold them) are all left out: the listing can't
    tell which of them is active, and showing the wrong table's numbers is worse than not refreshing. A widget naming
    one of them is refused by the check and keeps its saved data.
    """
    suffix = ".parquet"
    names = {entry.get("name") for entry in files if isinstance(entry, dict)}
    tables = sorted(
        name[:-len(suffix)] for name in names
        if isinstance(name, str) and name.endswith(suffix) and len(name) > len(suffix)
    )
    spellings = Counter(_foldName(name) for name in tables)
    return tuple(name for name in tables if spellings[_foldName(name)] == 1)


def _pythonResult(output: str) -> dict:
    """The chart dict a saved Python widget printed, or `_RerunFailure` naming only the kind of failure."""
    try:
        result = json.loads(output)
    except ValueError:
        text = output.strip() if isinstance(output, str) else ""
        if text.startswith("Execution timed out"):
            raise _RerunFailure("timed out")
        if text.startswith("Concurrency limit reached"):
            raise _RerunFailure("concurrency limit")
        if text.startswith("Traceback"):
            raise _RerunFailure(_exceptionClass(text))
        raise _RerunFailure("not JSON")
    if isinstance(result, dict) and "error" in result:
        raise _RerunFailure("error key")
    if not isinstance(result, dict):
        raise _RerunFailure("not JSON")
    return result


class DashboardService:
    """
    Service class for managing dashboards, pages, widgets, and data retrieval.

    Handles creation and management of dashboard pages and widgets, exporting widgets, retrieving data, editing widget positions, deleting dashboard elements, and extracting all columns from project tables.
    Interacts with the Supabase client and manages dashboard configurations and widget data in storage.
    """
    def __init__(self) -> None:
        """
        Initializes the DashboardService and sets up the Supabase client.
        """
        logger.info("Initializing Dashboard Service.")
        self.client = client

    @staticmethod
    def _rerunWidget(widget: dict, filters: list | None, projectId: str, rerunTables: Sequence[str] | None) -> tuple[dict, bool]:
        """Re-run one saved widget; see `_rerunWidgetProduced`. Returns the widget copy and whether the run succeeded."""
        fresh, produced = DashboardService._rerunWidgetProduced(widget, filters, projectId, rerunTables)
        return fresh, produced is not None

    @staticmethod
    def _rerunWidgetProduced(widget: dict, filters: list | None, projectId: str, rerunTables: Sequence[str] | None,
                             manager: REPLManager | None = None, waitForSlot: bool = True) -> tuple[dict, dict | None]:
        """
        Re-run one saved widget in its own form and return a copy with the new chart data.

        A ChartRequest runs through the SQL path with lenient limits. Anything else is the old Python, run with the
        filters as run input. `generatedCode`, `id` and `layout` are never changed.

        Args:
            widget (dict): The saved widget.
            filters (list | None): The sidebar filters, if any.
            projectId (str): The project.
            rerunTables (Sequence[str] | None): Names of every table of the project, active or inactive (the tables a
                saved Python widget can read), for the SQL check, in the order it should prefer a spelling; see
                `_rerunTables`. None means no list could be read, so a ChartRequest widget fails (a Python widget
                does not need it).
            manager (REPLManager | None): The manager to run with; None is the dashboard's `replManager`.
            waitForSlot (bool): False makes one attempt at each slot: a full sandbox raises at once, and a full
                project semaphore fails a Python run at once.

        Returns:
            tuple[dict, dict | None]: The widget copy, and the keys the run produced (None when it failed, and
                the widget is returned as it was). A Python run produces every key of its output except `id`,
                `layout` and `generatedCode`; a ChartRequest run produces the chart keys it returned. A refresh
                saves exactly these keys.

        Raises:
            SandboxBusyError: The sandbox has no free slot. Nothing is returned for the widget.
        """
        widget = widget.copy()
        form = "chartRequest"
        manager = replManager if manager is None else manager
        # Only a no-wait run names the argument, so the re-runs call exactly as before.
        noWait = {} if waitForSlot else {"waitForSlot": False}
        try:
            request = decodeGeneratedCode(widget.get("generatedCode"))
            if request is not None:
                if rerunTables is None:
                    raise ValueError("the project's table list could not be read")
                result = renderChartRequest(manager, projectId, request, rerunTables, filters=filters, lenient=True, **noWait)
            else:
                form = "python"
                code = widget.get("generatedCode")
                if isinstance(code, str) and "```" in code:
                    code = _remove_code_fences(code)
                result = _pythonResult(manager.run(code, projectId=projectId, filters=filters, **noWait))
        except Exception as error:
            if isBusy(error):
                raise
            # Widget id, form and failure kind only: output text and filter values can hold data.
            kind = error.kind if isinstance(error, _RerunFailure) else type(error).__name__
            logger.warning(f"Widget {widget.get('id')} could not be re-run ({form}): {kind}")
            return widget, None
        kept = {key: widget.get(key) for key in ("id", "layout", "generatedCode") if key in widget}
        produced = (
            {key for key in result if key not in ("id", "layout", "generatedCode")}
            if request is None
            else {key for key in _CHART_KEYS if key in result}
        )
        widget.update({key: result[key] for key in produced})
        widget.update(kept)
        ensureScatterMapPointLabels(widget)
        return widget, {key: widget[key] for key in produced}

    @staticmethod
    def _emptiedWidget(widget: dict) -> dict:
        """A copy of a widget whose re-run failed under a filter: an empty chart of its own type, never old numbers."""
        widget = widget.copy()
        try:
            empty = emptyChart(widget.get("chartType"), widget.get("title"), widget.get("xLabels") or None, widget.get("yLabels") or None)
        except ValueError:
            return widget
        savedLabel = widget.get("label")
        if widget.get("chartType") == "card" and isinstance(savedLabel, str) and savedLabel:
            empty["label"] = savedLabel
        widget.update(empty)
        return widget

    @staticmethod
    def _isRerunnable(widget: object) -> bool:
        """
        Whether a saved widget has code worth re-running.

        A widget needs `generatedCode` that is a non-empty string and not the failure card of an automatic
        dashboard. A missing `chartType` does not matter: such a widget (an automatic dashboard chart that
        failed when it was created) is re-run too, so a refresh can recover it. A widget without code, and the
        failure card, have nothing to re-run.
        """
        if not isinstance(widget, dict):
            return False
        code = widget.get("generatedCode")
        if not widget.get("chartType") and not (isinstance(code, str) and code.strip()):
            return False
        return not (isinstance(code, str) and code.lstrip().startswith(FAILED_CODE_PREFIX))

    @staticmethod
    def _usesChartRequest(widget: dict) -> bool:
        try:
            return decodeGeneratedCode(widget.get("generatedCode")) is not None
        except ValueError:
            return True

    def _rerunWidgets(self, widgets: list, filters: list | None, projectId: str) -> list[tuple[dict, bool]]:
        """Re-run every re-runnable widget, four at a time. A widget that isn't re-runnable comes back (widget, False)."""
        return [(widget, produced is not None) for widget, produced in self._rerunProduced(widgets, filters, projectId)]

    def _rerunProduced(self, widgets: list, filters: list | None, projectId: str) -> list[tuple[dict, dict | None]]:
        """Like `_rerunWidgets`, but each result carries the keys the run produced (None when it failed or didn't run)."""
        todo = [widget for widget in widgets if self._isRerunnable(widget)]
        rerunTables: Sequence[str] | None = ()
        if any(self._usesChartRequest(widget) for widget in todo):
            rerunTables = self._rerunTables(projectId)
        with ThreadPoolExecutor(max_workers = 4) as executor:
            outcomes = iter(list(executor.map(lambda widget: self._rerunWidgetProduced(widget, filters, projectId, rerunTables), todo)))
        return [next(outcomes) if self._isRerunnable(widget) else (widget, None) for widget in widgets]

    def _rerunTables(self, projectId: str) -> tuple[str, ...] | None:
        """
        The tables a saved ChartRequest widget may name when it is re-run: every table of the project, active or
        inactive, exactly the set a saved Python widget can read. New chart generation is not affected: it still
        sees and accepts only active tables.

        The list comes from metadata.json. When that can't be read (or isn't an object), it comes from the project's
        stored table files, the `<table>.parquet` files a Python widget reads. When neither can be read, None: the
        ChartRequest widgets are not re-run, while the Python ones still are. A busy sandbox error propagates.
        Never logs an error's message, which can hold table names.

        The tuple's order is fixed (`_metadataTableNames`, `_storedTableNames`): the SQL check keeps the first
        spelling it sees of names that differ only in case, so a set here would resolve them differently per worker.
        From metadata a clash resolves to the active table; the fallback leaves every clashing name out.
        """
        try:
            metadata = readJson(projectId, "metadata.json")
            if not isinstance(metadata, dict):
                raise ValueError("metadata.json is not an object")
            return _metadataTableNames(metadata)
        except Exception as error:
            if isBusy(error):
                raise
            logger.warning(f"The table list of project {projectId} could not be read from its metadata ({type(error).__name__}); its chart widgets use the stored table files.")
        try:
            return _storedTableNames(listProjectFiles(self.client, projectId))
        except Exception as error:
            if isBusy(error):
                raise
            # Only the new chart widgets need the list; the Python ones still run.
            logger.warning(f"The stored table list of project {projectId} could not be read either ({type(error).__name__}); its chart widgets are not re-run.")
            return None

    @staticmethod
    def _getDataTypes(projectId: str, tableName: str) -> list[dict]:   
        """
        Retrieve data types and metadata for all columns in a given table.

        Args:
            projectId (str): The project identifier.
            tableName (str): The table name.

        Returns:
            list[dict]: List of dictionaries containing column metadata.
        """
        df = decodeStoredTable(projectId, tableName, readTableBytes(projectId, tableName)).to_pandas()
        numericals = ["int64", "float64", "float32", "int32"]
        categoricals = ["bool", "category", "object", "string"]
        datetimeTypes = ["datetime64[ns]", "datetime64[ns, tz]"]
        allColumns = list()
        for column in df.columns:
            dtype = df[column].dtype
            if dtype in numericals:
                columnInfo = dict()
                columnInfo["columnName"] = column
                columnInfo["type"] = dtype.name
                columnInfo["min"] = df[column].min()
                columnInfo["max"] = df[column].max()
                allColumns.append(columnInfo)
            elif df[column].dtype in datetimeTypes:
                columnInfo = dict()
                columnInfo["columnName"] = column
                columnInfo["type"] = dtype.name
                columnInfo["min"] = str(df[column].min())
                columnInfo["max"] = str(df[column].max())
                allColumns.append(columnInfo)
            else:
                columnInfo = dict()
                columnInfo["columnName"] = column
                columnInfo["type"] = dtype.name
                columnInfo["uniqueValues"] = [str(x) for x in df[column].unique().tolist()]
                allColumns.append(columnInfo)
        return allColumns

    def createPage(self, details: CreatePage) -> str:
        """
        Create a new dashboard page for a project.

        Args:
            details (CreatePage): Details of the page to create.

        Returns:
            str: The unique page ID of the newly created page.

        Raises:
            CustomException: For any errors during page creation.
        """
        try:
            pageId = str(uuid.uuid4())
            with dashboardConfigLock(details.projectId):
                if "dashboardConfig.json" in [x.get("name") for x in self.client.storage.from_("AnalyticsHub").list(path = details.projectId, options = {"search": "dashboardConfig.json"})]:
                    dashboardConfig = readJson(details.projectId, "dashboardConfig.json")
                    dashboardConfig[pageId] = {"name": details.pageName, "widgets": []}
                else:
                    dashboardConfig = {pageId: {"name": details.pageName, "widgets": []}}
                with io.BytesIO() as buffer:
                    buffer.write(json.dumps(dashboardConfig, indent=4).encode("utf-8"))
                    buffer.seek(0)
                    _ = self.client.storage.from_("AnalyticsHub").upload(path = f"{details.projectId}/dashboardConfig.json", file = buffer.getvalue(), file_options = {"upsert": "true"})
            updateProjectModifiedAt(details.projectId)
            return pageId
        except DashboardBusyError:
            raise
        except Exception as e:
            exception = CustomException(e)
            logger.error(exception)
            raise exception  

    def getAllPages(self, projectId: str) -> list:
        """
        Retrieve all dashboard pages for a given project.

        Args:
            projectId (str): The project identifier.

        Returns:
            list: List of dictionaries containing page names and IDs.

        Raises:
            CustomException: For any errors during retrieval.
        """
        try:
            if "dashboardConfig.json" in [x.get("name") for x in self.client.storage.from_("AnalyticsHub").list(path = projectId, options = {"search": "dashboardConfig.json"})]:
                dashboardConfig = readJson(projectId, "dashboardConfig.json")
                pages = [{"pageName": dashboardConfig[x]["name"], "pageId": x} for x in dashboardConfig.keys()]
            else:
                pages = list()
            return pages
        except Exception as e:
            exception = CustomException(e)
            logger.error(exception)
            raise exception   
        
    def _exportedCardData(self, details: ExportToDashboard, widgetId: str) -> object:
        """
        The value to save for an exported card: the number its query gives, when the client sent it as that number's text.

        The client exports a card's value with `String(value)`, so the number 48213 and a text value "48213" (a year or
        an id the query returns as text) arrive the same way. A number the backend sent as card text ("21.37M",
        "4,512"; see `formatCardValue`) arrives as that text, and is saved as the number when the run's number shows as
        the same text. A re-run returns the query's own type, and the client shows
        a number with thousands separators and text as it is. So a card whose text could be a number is run once, the way
        a filter re-runs it but with no filters, and the number is saved only when the run gives a number equal to the
        text or shown as that same card text. The run uses `cardCheckManager`: the Panel's 35 s, and no wait for a slot. Anything else keeps the text,
        exactly as before: text `String(number)` never gives, a text value, a run that fails, times out or gives another
        value (the data changed since the Panel ran), a busy sandbox, and a card with no code to run. Nothing else is
        taken from the run.

        Args:
            details (ExportToDashboard): The exported widget.
            widgetId (str): The new widget's id, for the run's log lines.

        Returns:
            object: The data to save.
        """
        text = details.data
        if details.chartType != "card" or not isinstance(text, str):
            return text
        plainNumber = _NUMBER_TEXT.fullmatch(text) is not None
        if not plainNumber and not isCardText(text):
            return text
        widget = {"id": widgetId, "chartType": "card", "generatedCode": details.generatedCode}
        if not details.generatedCode.strip() or not self._isRerunnable(widget):
            return text
        try:
            rerunTables = self._rerunTables(details.projectId) if self._usesChartRequest(widget) else ()
            _, produced = self._rerunWidgetProduced(widget, None, details.projectId, rerunTables, cardCheckManager, waitForSlot=False)
        except Exception as error:
            # A busy sandbox (the re-run path lets only that through): the export goes ahead with the text. The
            # error's type only, as the re-runs log.
            logger.warning(f"Card {widgetId} was exported as text: its query could not be run ({type(error).__name__}).")
            return text
        value = produced.get("data") if produced else None
        # isfinite only on a float: on an int above about 1.8e308 it raises OverflowError.
        if isinstance(value, bool) or not isinstance(value, (int, float)) or (isinstance(value, float) and not isfinite(value)):
            return text
        if formatCardValue(value) != text and not (plainNumber and float(text) == value):
            return text
        return value

    def exportToDashboard(self, details: ExportToDashboard) -> str:
        """
        Export a widget to a dashboard page.

        A card exported as the text of a number is saved as that number when its query gives it; see
        `_exportedCardData`. That run happens before the dashboard is read, so the read-to-save window stays short.

        Args:
            details (ExportToDashboard): Details of the widget and page to export to.

        Returns:
            str: The unique widget ID of the newly exported widget.

        Raises:
            CustomException: For any errors during export.
        """
        try:
            widgetId = str(uuid.uuid4())
            data = self._exportedCardData(details, widgetId)
            newWidget = {
                "id": widgetId,
                "chartType": details.chartType,
                "title": details.title,
                "label": details.label,
                "xLabels": details.xLabels,
                "yLabels": details.yLabels,
                "data": data,
                "map": details.map,
                "layout": details.layout,
                "generatedCode": details.generatedCode
            }
            with dashboardConfigLock(details.projectId):
                dashboardConfig = readJson(details.projectId, "dashboardConfig.json")
                pageDict = dashboardConfig.get(details.page)
                pageDict["widgets"].append(newWidget)
                dashboardConfig[details.page] = pageDict
                with io.BytesIO() as buffer:
                    buffer.write(json.dumps(dashboardConfig, indent=4).encode("utf-8"))
                    buffer.seek(0)
                    _ = self.client.storage.from_("AnalyticsHub").upload(path = f"{details.projectId}/dashboardConfig.json", file = buffer.getvalue(), file_options = {"upsert": "true"})
            updateProjectModifiedAt(details.projectId)
            return widgetId
        except DashboardBusyError:
            raise
        except Exception as e:
            exception = CustomException(e)
            logger.error(exception)
            raise exception  
        
    def copyWidget(self, details: CopyWidget) -> str:
        """
        Copy a saved widget onto another dashboard page of the same project.

        The copy is the stored widget exactly (chart, data, code, `query`) with a new id, placed at the left edge
        below the target page's lowest widget at its original width and height. Copying within one page is refused.

        Args:
            details (CopyWidget): The project, the widget's page and id, and the page to copy it to.

        Returns:
            str: The copy's widget id.

        Raises:
            CustomException: 400 when the target is the widget's own page, 404 when a page or the widget is missing,
                500 for any other failure.
        """
        try:
            if details.sourcePage == details.targetPage:
                raise CustomException(ValueError("Copy target is the source page"), statusCode=400,
                    uiMessage="Choose a different dashboard to copy this chart to.")
            with dashboardConfigLock(details.projectId):
                try:
                    dashboardConfig = readJson(details.projectId, "dashboardConfig.json")
                except StorageObjectNotFound:
                    dashboardConfig = {}
                sourcePage = dashboardConfig.get(details.sourcePage)
                targetPage = dashboardConfig.get(details.targetPage)
                widget = next((w for w in (sourcePage or {}).get("widgets", []) if isinstance(w, dict) and w.get("id") == details.widgetId), None)
                if widget is None or not isinstance(targetPage, dict):
                    raise CustomException(KeyError("Copy source widget or target page not found"), statusCode=404,
                        uiMessage="Widget or dashboard not found.")
                targetWidgets = targetPage.setdefault("widgets", [])
                bottom = max((w["layout"].get("y", 0) + w["layout"].get("h", 0) for w in targetWidgets
                              if isinstance(w, dict) and isinstance(w.get("layout"), dict)), default=0)
                widgetId = str(uuid.uuid4())
                copy = json.loads(json.dumps(widget))
                copy["id"] = widgetId
                # A stored grid key "i" names the original; the client keys grid items by it, so the copy drops it.
                copy["layout"] = {**{k: v for k, v in (copy.get("layout") or {}).items() if k != "i"}, "x": 0, "y": bottom}
                targetWidgets.append(copy)
                with io.BytesIO() as buffer:
                    buffer.write(json.dumps(dashboardConfig, indent=4).encode("utf-8"))
                    buffer.seek(0)
                    _ = self.client.storage.from_("AnalyticsHub").upload(path = f"{details.projectId}/dashboardConfig.json", file = buffer.getvalue(), file_options = {"upsert": "true"})
            updateProjectModifiedAt(details.projectId)
            return widgetId
        except CustomException:
            raise
        except Exception as e:
            exception = CustomException(e)
            logger.error(exception)
            raise exception

    def _saveRefreshed(self, details: GetData, produced: dict) -> dict | None:
        """
        Save refreshed widget data into the latest dashboard, not the copy read before the re-runs.

        The re-runs can take minutes, so the dashboard may have changed meanwhile (a widget deleted, a layout
        moved). The file is read again and each refreshed widget is merged by `id` into that copy: only the keys the
        re-run produced change (`produced` maps widget id to them), so an edit made meanwhile to any other key stays. A widget that no longer exists
        is skipped. Nothing is uploaded when no widget was merged.

        Returns:
            dict | None: The latest page (with its `id`), as saved, or as it already is when nothing was merged
                (every refreshed widget was deleted meanwhile). None when the page is gone from the latest file.
        """
        with dashboardConfigLock(details.projectId):
            latest = readJson(details.projectId, "dashboardConfig.json")
            latestPage = latest.get(details.page)
            if not isinstance(latestPage, dict) or not isinstance(latestPage.get("widgets"), list):
                return None
            merged = 0
            for widget in latestPage["widgets"]:
                keys = produced.get(widget.get("id")) if isinstance(widget, dict) else None
                if keys is not None:
                    widget.update(keys)
                    merged += 1
            if merged:
                with io.BytesIO() as buffer:
                    buffer.write(json.dumps(latest, indent=4).encode("utf-8"))
                    buffer.seek(0)
                    _ = self.client.storage.from_("AnalyticsHub").upload(path = f"{details.projectId}/dashboardConfig.json", file = buffer.getvalue(), file_options = {"upsert": "true"})
        return {**latestPage, "id": details.page}

    def getData(self, details: GetData) -> dict:
        """
        Retrieve data for a dashboard page, applying filters if provided.

        Args:
            details (GetData): Details specifying the project, page, and filters.

        Returns:
            dict: Dictionary containing page and widget data.

        Raises:
            CustomException: For any errors during data retrieval.
        """
        try:
            dashboardConfig = readJson(details.projectId, "dashboardConfig.json")
            pageInfo = dashboardConfig.get(details.page)
            pageInfo["id"] = details.page
            if (not details.filters) and (not details.refresh):
                pass
            elif (details.filters) and (not details.refresh):
                widgets = pageInfo.get("widgets")
                outcomes = self._rerunWidgets(widgets, details.filters, details.projectId)
                pageInfo["widgets"] = [widget if succeeded else (self._emptiedWidget(widget) if self._isRerunnable(widget) and widget.get("chartType") else widget) for widget, succeeded in outcomes]
            elif (not details.filters) and (details.refresh):
                widgets = pageInfo.get("widgets")
                outcomes = self._rerunProduced(widgets, None, details.projectId)
                if any(produced is not None for _, produced in outcomes):
                    for saved, (fresh, produced) in zip(widgets, outcomes):
                        if produced is not None:
                            saved.update(fresh)
                    pageInfo = self._saveRefreshed(details, {fresh.get("id"): produced for fresh, produced in outcomes if produced is not None and fresh.get("id") is not None}) or pageInfo
            else:
                raise ValueError("Filters and Refresh cannot be implemented simultaneously.")
            widgets = pageInfo.get("widgets")
            if isinstance(widgets, list):
                for widget in widgets:
                    ensureScatterMapPointLabels(widget)
            return pageInfo
        except DashboardBusyError:
            raise
        except Exception as e:
            if isBusy(e):
                # Nothing was saved: the widgets keep their last data, and the caller can retry.
                exception = CustomException(e, statusCode=503, uiMessage=BUSY_MESSAGE, errorCode=BUSY_CODE)
            else:
                exception = CustomException(e)
            logger.error(exception)
            raise exception
        
    def editWidgetPosition(self, details: EditWidgetPosition) -> dict:
        """
        Edit the position/layout of widgets on a dashboard page.

        Args:
            details (EditWidgetPosition): Details specifying the project, page, and new widget layouts.

        Returns:
            dict: Updated page information with new widget layouts.

        Raises:
            CustomException: For any errors during update.
        """
        try:
            with dashboardConfigLock(details.projectId):
                dashboardConfig = readJson(details.projectId, "dashboardConfig.json")
                pageInfo = dashboardConfig.get(details.pageId)
                pageInfo["name"] = details.pageName
                widgets = pageInfo.get("widgets")
                if details.widgets:
                    for newWidget in details.widgets:
                        newWidgetId = newWidget.get("id")
                        for widget in widgets:
                            widgetId = widget.get("id")
                            if widgetId == newWidgetId:
                                widget["layout"] = newWidget["layout"]
                            else:
                                continue
                with io.BytesIO() as buffer:
                    buffer.write(json.dumps(dashboardConfig, indent = 4).encode("utf-8"))
                    buffer.seek(0)
                    self.client.storage.from_("AnalyticsHub").upload(path = f"{details.projectId}/dashboardConfig.json", file = buffer.getvalue(), file_options = {"upsert": "true"})
            updateProjectModifiedAt(details.projectId)
            return pageInfo
        except DashboardBusyError:
            raise
        except Exception as e:
            exception  = CustomException(e)
            logger.error(exception)
            raise exception

    def _reconcileInsightChartedStatus(self, projectId: str, dashboardConfig: dict) -> None:
        """
        Reconcile the isCharted flag in insights.json after a dashboard
        element has been deleted.

        Collects all 'query' values from remaining widgets across all pages,
        then sets isCharted=False for any insight whose query is no longer
        represented on any dashboard page.

        Args:
            projectId (str): The project identifier.
            dashboardConfig (dict): The *already-updated* dashboard config
                                    (after the element has been removed).
        """
        try:
            # Collect all query strings still present on the dashboard
            remainingQueries = set()
            for pageId, pageData in dashboardConfig.items():
                for widget in pageData.get("widgets", []):
                    query = widget.get("query")
                    if query:
                        remainingQueries.add(query)

            # Load insights.json
            insightsFileNames = [
                x.get("name")
                for x in self.client.storage.from_("AnalyticsHub").list(path=projectId, options={"search": "insights.json"})
            ]
            if "insights.json" not in insightsFileNames:
                return

            insights = readJson(projectId, "insights.json")

            # Reset isCharted for insights whose query is no longer on the dashboard
            changed = False
            for insight in insights.get("insights", []):
                wasCharted = insight.get("isCharted", False)
                shouldBeCharted = insight.get("query") in remainingQueries
                if wasCharted and not shouldBeCharted:
                    insight["isCharted"] = False
                    changed = True

            if changed:
                with io.BytesIO() as buffer:
                    buffer.write(json.dumps(insights, indent=4).encode("utf-8"))
                    buffer.seek(0)
                    self.client.storage.from_("AnalyticsHub").upload(
                        path=f"{projectId}/insights.json",
                        file=buffer.getvalue(),
                        file_options={"upsert": "true"},
                    )
                logger.info(f"Reconciled isCharted flags in insights.json for project {projectId}.")
        except Exception as e:
            # Non-fatal: log but do not propagate so the delete itself still succeeds
            logger.warning(f"Failed to reconcile insight charted status for project {projectId}: {e}")

    def deleteDashboardElement(self, details: DeleteDashboardElement) -> None:
        """
        Delete a dashboard element (page or widget) from a project.
        After deletion, reconciles insights.json to reset the isCharted flag
        for any KPIs whose widgets are no longer on any dashboard page.

        Args:
            details (DeleteDashboardElement): Details specifying the element to delete.

        Raises:
            CustomException: For any errors during deletion.
        """
        try:
            with dashboardConfigLock(details.projectId):
                dashboardConfig = readJson(details.projectId, "dashboardConfig.json")
                if details.deletionObject == "page":
                    dashboardConfig.pop(details.id)
                elif details.deletionObject == "widget":
                    for pageId in dashboardConfig.keys():
                        page = dashboardConfig.get(pageId)
                        pageWidgets = page.get("widgets")
                        for widget in pageWidgets:
                            if widget.get("id") == details.id:
                                pageWidgets.remove(widget)
                                break
                            else: continue
                with io.BytesIO() as buffer:
                    buffer.write(json.dumps(dashboardConfig, indent=4).encode("utf-8"))
                    buffer.seek(0)
                    _ = self.client.storage.from_("AnalyticsHub").upload(path = f"{details.projectId}/dashboardConfig.json", file = buffer.getvalue(), file_options = {"upsert": "true"})

            # Reconcile insights.json — reset isCharted for removed KPIs
            self._reconcileInsightChartedStatus(details.projectId, dashboardConfig)

            updateProjectModifiedAt(details.projectId)
            return
        except DashboardBusyError:
            raise
        except Exception as e:
            exception = CustomException(e)
            logger.error(exception)
            raise exception
        
    def getAllColumns(self, projectId: str) -> dict:
        """
        Retrieve all columns and their metadata for all tables in a project.

        Args:
            projectId (str): The project identifier.

        Returns:
            dict: Dictionary mapping table names to lists of column metadata.

        Raises:
            CustomException: For any errors during retrieval.
        """
        try:
            dataTables = ["".join(os.path.splitext(x.get("name"))[:-1]) for x in listProjectFiles(client, projectId) if x.get("name").endswith(".parquet")]
            with ThreadPoolExecutor(max_workers = 5) as executor:
                results = executor.map(self._getDataTypes, [projectId] * len(dataTables), dataTables)
            results = list(results)
            results = {x: y for x, y in zip(dataTables, results)}
            return results
        except Exception as e:
            exception = tableReadException(e) or CustomException(e)
            logger.error(exception)
            raise exception
        
    @staticmethod   
    def _pullData(connection: dict):
        """
        Retrieve data from a database connection as a pandas DataFrame.

        Args:
            connection (dict): Dictionary containing database connection details,
                including type, user, password, host, port, db, and table.

        Returns:
            pandas.DataFrame: DataFrame containing the contents of the specified table.

        Raises:
            CustomException: For any errors during data retrieval or connection issues.
        """
        if connection.get("type") == "MySQL/PostgreSQL":
            connStr = URL.create(
                "mysql+pymysql",
                username=connection.get("user"),
                password=connection.get("password"),
                host=connection.get("host"),
                port=connection.get("port"),
                database=connection.get("db"),
            )
            engine = create_engine(connStr)
            dataFrame = pd.read_sql(f"SELECT * FROM {connection.get('table')}", engine, parse_dates = True)
            return dataFrame
        else:
            ...
        
    def _updateMetadataShapes(self, projectId: str, shapes: dict) -> None:
        """Override the row/column counts in metadata.json with fresh deterministic values.

        Args:
            projectId (str): The project identifier.
            shapes (dict): ``{tableName: [rows, cols]}`` from the just-refreshed data.
        """
        try:
            files = [x.get("name") for x in client.storage.from_("AnalyticsHub").list(path = projectId, options = {"search": "metadata.json"})]
            if "metadata.json" not in files:
                return
            metadata = readJson(projectId, "metadata.json")
            changed = False
            for tableName, shape in shapes.items():
                if metadata.get(tableName, {}).get("shape") != shape:
                    metadata.setdefault(tableName, {})["shape"] = shape
                    changed = True
            if not changed:
                return
            with io.BytesIO() as buffer:
                buffer.write(json.dumps(metadata, indent=4).encode("utf-8"))
                buffer.seek(0)
                client.storage.from_("AnalyticsHub").upload(
                    path = f"{projectId}/metadata.json",
                    file = buffer.getvalue(),
                    file_options = {"upsert": "true"}
                )
        except Exception as e:
            logger.warning(f"Failed to update metadata shapes after refresh for {projectId}: {e}")

    def pullDataInParallel(self, projectId: str) -> dict:
        """
        Retrieve data from multiple databases in parallel and upload results to the NubrixAI storage bucket.

        Args:
            projectId (str): The project identifier used to locate the connections.json file.

        Returns:
            dict: Dictionary containing the operation status, e.g., {"status": "SUCCESS"}.

        Raises:
            CustomException: For any errors encountered during data extraction or upload.
        """
        try:
            if "connections.json" in [x.get("name") for x in client.storage.from_("AnalyticsHub").list(path = projectId, options = {"search": "connections.json"})]:
                databaseConnections = readJson(projectId, "connections.json")
            else:
                return {"status": "SUCCESS"}
            connections = databaseConnections.values()
            with ThreadPoolExecutor(max_workers = 4) as executor:
                futures = [executor.submit(self._pullData, connection) for connection in connections]
                results = [x.result() for x in futures]
                results = {connection.get("table"): result for connection, result in zip(connections, results)}
            try:
                for result in results:
                    # A folder rather than an open temporary file, which other writers cannot reopen on every platform.
                    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
                        path = os.path.join(folder, "table.parquet")
                        writeStoredTableToPath(results[result], projectId, result, path)
                        _ = self.client.storage.from_("AnalyticsHub").upload(
                            file = path,
                            path = f"{projectId}/{result + '.parquet'}",
                            file_options = {"upsert": "true"}
                        )
                # Deterministically refresh row/column counts in metadata.json so
                # they never drift from the just-refreshed parquet files.
                shapes = {name: [int(len(df.index)), int(len(df.columns))] for name, df in results.items()}
                self._updateMetadataShapes(projectId, shapes)
            finally:
                # Drop the cached tables so fetch/classify see the new data, even when a later upload
                # failed after earlier tables were already replaced.
                try:
                    from utils.initMethods import invalidate_data_cache
                    invalidate_data_cache(projectId=projectId)
                except Exception as e:
                    logger.warning(f"Failed to invalidate data cache after refresh for {projectId}: {e}")
            updateProjectModifiedAt(projectId)
            return {"status": "SUCCESS"}
        except Exception as e:
            # A table over the size limit is refused with its own 413; any other failure stays a generic 500.
            exception = tableWriteException(e) or CustomException(e)
            logger.error(exception)
            raise exception
    

dashboardService = DashboardService()
