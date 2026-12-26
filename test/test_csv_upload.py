import asyncio
import io
import unittest
import zipfile
from types import SimpleNamespace
from unittest import mock

import numpy as np
import pandas as pd
import pyarrow.parquet as pq
import pytest
from fastapi import UploadFile

from api.services.dataLoadService import DataLoadService
from utils import storedTables
from utils.exceptionHandler import CustomException
from utils.sandboxSlots import SandboxBusyError
from utils.storedTables import MARKER_KEY, markerIsValid, readFooter


class CsvUploadTests(unittest.TestCase):
    def test_csv_reader_detects_semicolon_delimited_uploads(self):
        df = DataLoadService._readCsvUpload(
            b'"age";"job";"balance"\n30;"unemployed";1787\n'
        )

        self.assertEqual(["age", "job", "balance"], list(df.columns))
        self.assertEqual("unemployed", df.loc[0, "job"])


PROJECT = "project_1"
CLAIMS = [{"transformation_id": "t1", "latest_approved_artifact": {"table_name": "sales"}}]


class _Bucket:
    """Keeps the bytes of every upload, because the temporary file is gone once the upload returns."""

    def __init__(self):
        self.uploads = {}

    def upload(self, file, path, file_options=None):
        with open(file, "rb") as stored:
            self.uploads[path] = stored.read()


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("SUPABASE_KEY", "unit-test-key")
    monkeypatch.delenv("STORED_TABLE_NORMALISE", raising=False)
    monkeypatch.delenv("STORED_TABLE_MAX_DECODED_BYTES", raising=False)
    storedTables._missingKeyWarned = False


@pytest.fixture
def loader():
    """A real DataLoadService over a fake bucket, with name claims and everything after the upload stubbed."""
    from api.services.managementService import managementService

    bucket = _Bucket()
    service = object.__new__(DataLoadService)
    service.client = SimpleNamespace(storage=SimpleNamespace(from_=lambda _name: bucket))
    service.bucket = bucket
    service._acceptTableName = mock.Mock(return_value=CLAIMS)
    service._releaseTableName = mock.Mock(return_value=[])
    service._restoreClaims = mock.Mock()
    service.metadata = mock.Mock(return_value={})
    with (
        mock.patch.object(managementService, "generateMetadataForTables", service.metadata),
        mock.patch("api.services.dataLoadService.forget_table"),
        mock.patch("api.services.dataLoadService.updateProjectModifiedAt"),
    ):
        yield service


def _upload(csv: bytes, name: str = "sales.csv"):
    upload = mock.Mock(filename=name)
    upload.read = mock.AsyncMock(return_value=csv)
    return upload


def _assertMarked(loader, tableName: str):
    stored = loader.bucket.uploads[f"{PROJECT}/{tableName}.parquet"]
    metadata = readFooter(stored)
    assert metadata is not None
    assert markerIsValid(metadata, PROJECT, tableName)
    assert not markerIsValid(metadata, PROJECT, "another")
    return stored


def test_csvUploadStoresAMarkedTable(loader):
    asyncio.run(loader.loadCsvData(PROJECT, [_upload(b"amount,label\n1,a\n2,b\n")]))

    stored = _assertMarked(loader, "sales")
    assert pd.read_parquet(io.BytesIO(stored))["amount"].tolist() == [1, 2]


def test_excelUploadStoresAMarkedTable(loader):
    sheets = {"Q1": pd.DataFrame({"amount": [1, 2]})}
    with mock.patch("api.services.dataLoadService.pd.read_excel", return_value=sheets):
        asyncio.run(loader.loadExcelData(PROJECT, [_upload(b"x", "book.xlsx")]))

    _assertMarked(loader, "book_Q1")


def _macroWorkbook() -> bytes:
    """An .xlsm: openpyxl's .xlsx with the macro-enabled content type and a macro part, as Excel saves it."""
    plain, macro = io.BytesIO(), io.BytesIO()
    pd.DataFrame({"amount": [1, 2]}).to_excel(plain, sheet_name="Q1", index=False)
    with zipfile.ZipFile(plain) as source, zipfile.ZipFile(macro, "w") as target:
        for name in source.namelist():
            part = source.read(name)
            if name == "[Content_Types].xml":
                part = part.replace(
                    b"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml",
                    b"application/vnd.ms-excel.sheet.macroEnabled.main+xml",
                )
                assert b"macroEnabled" in part
            target.writestr(name, part)
        target.writestr("xl/vbaProject.bin", b"macros")
    return macro.getvalue()


@pytest.mark.parametrize("name", ["book.xlsm", "BOOK.XLSM"])
def test_macroWorkbookIsLoadedLikeAnyExcelFile(loader, name):
    asyncio.run(loader.loadExcelData(PROJECT, [_upload(_macroWorkbook(), name)]))

    stored = _assertMarked(loader, f"{name[:4]}_Q1")
    assert pd.read_parquet(io.BytesIO(stored))["amount"].tolist() == [1, 2]


def test_excelUploadStillRefusesOtherFileTypes(loader):
    with pytest.raises(CustomException) as caught:
        asyncio.run(loader.loadExcelData(PROJECT, [_upload(b"x", "book.docm")]))

    assert caught.value.statusCode == 415
    assert loader.bucket.uploads == {}


# ISS-097: two tables of one upload never share a name, because the later one would silently replace the first.
def _workbook(name: str, sheets: dict[str, list[int]]) -> UploadFile:
    book = io.BytesIO()
    with pd.ExcelWriter(book) as writer:
        for sheet, amounts in sheets.items():
            pd.DataFrame({"amount": amounts}).to_excel(writer, sheet_name=sheet, index=False)
    book.seek(0)
    return UploadFile(book, filename=name)


@pytest.mark.parametrize("books, table, sources", [
    ([("book.xls", ["Sales"]), ("book.xlsx", ["Sales"])], "book_Sales", "'book.xls' (sheet 'Sales') and 'book.xlsx' (sheet 'Sales')"),
    ([("a.xlsx", ["b_c"]), ("a_b.xlsx", ["c"])], "a_b_c", "'a.xlsx' (sheet 'b_c') and 'a_b.xlsx' (sheet 'c')"),
    ([("book.xlsx", ["Sales 2024", "Sales_2024"])], "book_Sales_2024", "'book.xlsx' (sheet 'Sales 2024') and 'book.xlsx' (sheet 'Sales_2024')"),
    ([("first.xlsx", ["Q1"]), ("book.xlsx", ["Q 1", "Q_1"])], "book_Q_1", "'book.xlsx' (sheet 'Q 1') and 'book.xlsx' (sheet 'Q_1')"),
])
def test_excelTablesThatWouldShareANameAreRefusedBeforeAnyIsStored(loader, books, table, sources):
    files = [_workbook(name, {sheet: [1, 2] for sheet in sheets}) for name, sheets in books]

    with pytest.raises(CustomException) as caught:
        asyncio.run(loader.loadExcelData(PROJECT, files))

    assert caught.value.statusCode == 409
    assert caught.value.uiMessage == f"A table named '{table}' would come from both {sources}. Please rename one of them and upload again."
    assert loader.bucket.uploads == {}
    loader._acceptTableName.assert_not_called()


def test_csvFilesThatWouldShareATableNameAreRefusedBeforeAnyIsStored(loader):
    files = [_upload(b"amount\n1\n", "sales 2024.csv"), _upload(b"amount\n2\n", "sales_2024.csv")]

    with pytest.raises(CustomException) as caught:
        asyncio.run(loader.loadCsvData(PROJECT, files))

    assert caught.value.statusCode == 409
    assert caught.value.uiMessage == "A table named 'sales_2024' would come from both 'sales 2024.csv' and 'sales_2024.csv'. Please rename one of them and upload again."
    assert loader.bucket.uploads == {}
    loader._acceptTableName.assert_not_called()


def test_pdfFilesThatWouldShareATableNameAreRefusedBeforeAnyIsRead(loader):
    files = [_upload(b"x", "report v1.pdf"), _upload(b"x", "report_v1.pdf")]
    extractor = mock.Mock(dpi=100)
    extractor.extractPagesParallel = mock.AsyncMock(return_value=[{"table": mock.Mock(rows=[[1]])}])
    extractor.planMerge.return_value = mock.Mock(groups=[mock.Mock(canonicalHeaders=["amount"], tableIndices=[0])])

    with (
        mock.patch("api.services.dataLoadService.fitz.open", return_value=mock.MagicMock()),
        mock.patch("api.services.dataLoadService.PdfTableExtractor", return_value=extractor),
        pytest.raises(CustomException) as caught,
    ):
        asyncio.run(loader.loadPdfData(PROJECT, files))

    assert caught.value.statusCode == 409
    assert caught.value.uiMessage == "A table named 'report_v1_table1' would come from both 'report v1.pdf' and 'report_v1.pdf'. Please rename one of them and upload again."
    assert loader.bucket.uploads == {}
    extractor.extractPagesParallel.assert_not_called()


def test_workbooksWithDifferentTableNamesAreAllStored(loader):
    files = [_workbook("book.xlsx", {"Sales": [1, 2], "Costs": [3]}), _workbook("other.xlsx", {"Sales": [4]})]

    asyncio.run(loader.loadExcelData(PROJECT, files))

    stored = {path: pd.read_parquet(io.BytesIO(data))["amount"].tolist() for path, data in loader.bucket.uploads.items()}
    assert stored == {f"{PROJECT}/book_Sales.parquet": [1, 2], f"{PROJECT}/book_Costs.parquet": [3], f"{PROJECT}/other_Sales.parquet": [4]}


def test_anUnsupportedFileInAnUploadIsRefusedBeforeAnyIsStored(loader):
    with pytest.raises(CustomException) as caught:
        asyncio.run(loader.loadExcelData(PROJECT, [_workbook("book.xlsx", {"Sales": [1]}), _upload(b"x", "book.docm")]))

    assert caught.value.statusCode == 415
    assert loader.bucket.uploads == {}


def test_oversizedUploadIsRefusedWith413(loader, monkeypatch):
    monkeypatch.setenv("STORED_TABLE_MAX_DECODED_BYTES", str(1 << 20))
    rows = "\n".join(str(number) for number in range(300_000))

    with pytest.raises(CustomException) as caught:
        asyncio.run(loader.loadCsvData(PROJECT, [_upload(f"amount\n{rows}\n".encode())]))

    assert caught.value.statusCode == 413
    assert caught.value.errorCode == "TABLE_TOO_LARGE"
    assert caught.value.uiMessage == "This table is too large to load (over 1 MiB)."
    assert loader.bucket.uploads == {}
    loader._restoreClaims.assert_called_once_with(PROJECT, "sales", CLAIMS)
    loader._releaseTableName.assert_not_called()


def test_excelWithAnOversizedSecondSheetGives413AndKeepsTheFirstTable(loader, monkeypatch):
    monkeypatch.setenv("STORED_TABLE_MAX_DECODED_BYTES", str(1024 * 1024))
    sheets = {"Q1": pd.DataFrame({"amount": [1, 2]}), "Q2": pd.DataFrame({"amount": np.arange(400_000, dtype="int64")})}

    with (
        mock.patch("api.services.dataLoadService.pd.read_excel", return_value=sheets),
        pytest.raises(CustomException) as caught,
    ):
        asyncio.run(loader.loadExcelData(PROJECT, [_upload(b"x", "book.xlsx")]))

    assert (caught.value.statusCode, caught.value.errorCode) == (413, "TABLE_TOO_LARGE")
    assert caught.value.uiMessage == "This table is too large to load (over 1 MiB)."
    assert list(loader.bucket.uploads) == [f"{PROJECT}/book_Q1.parquet"]
    loader._restoreClaims.assert_called_once_with(PROJECT, "book_Q2", CLAIMS)
    loader.metadata.assert_not_called()


def test_callbackRefusalRestoresClaimsAndReachesTheCallerAs413(loader):
    refusal = storedTables.TableTooLargeError("Table is 9 bytes decoded, over the limit of 1.")

    def refuse(path):
        raise refusal

    with pytest.raises(CustomException) as caught:
        loader._writeTable(PROJECT, "sales", CLAIMS, refuse)

    assert (caught.value.statusCode, caught.value.errorCode) == (413, "TABLE_TOO_LARGE")
    assert "bytes decoded" not in caught.value.uiMessage
    loader._restoreClaims.assert_called_once_with(PROJECT, "sales", CLAIMS)
    assert loader.bucket.uploads == {}


def test_missingKeyStoresAnUnmarkedTableAndNeverRaises(loader, monkeypatch):
    monkeypatch.delenv("SUPABASE_KEY")

    asyncio.run(loader.loadCsvData(PROJECT, [_upload(b"amount\n1\n2\n")]))

    stored = loader.bucket.uploads[f"{PROJECT}/sales.parquet"]
    metadata = readFooter(stored)
    assert metadata is not None
    assert MARKER_KEY not in (metadata.metadata or {})
    assert markerIsValid(metadata, PROJECT, "sales") is False
    assert pd.read_parquet(io.BytesIO(stored))["amount"].tolist() == [1, 2]


def test_busyMetadataStepIsLoggedAsAWarningWithTheTableName(loader):
    loader.metadata.side_effect = SandboxBusyError("no slot")
    with mock.patch("api.services.dataLoadService.logger") as log:
        newMetadata = asyncio.run(loader.loadCsvData(PROJECT, [_upload(b"amount\n1\n")]))

    assert newMetadata == {}
    assert f"{PROJECT}/sales.parquet" in loader.bucket.uploads
    warnings = [call.args[0] for call in log.warning.call_args_list]
    assert any("sales" in message and "CSV" in message for message in warnings)
    log.error.assert_not_called()


if __name__ == "__main__":
    unittest.main()


# ISS-023: only empty cells are missing; words such as None and NA are values, and ids with a blank stay integers.
WORDS = ["None", "NA", "NULL", "N/A", "nan"]


def _storedColumns(loader, tableName: str) -> dict:
    table = pq.read_table(io.BytesIO(loader.bucket.uploads[f"{PROJECT}/{tableName}.parquet"]))
    return {name: (str(table.schema.field(name).type), table.column(name).to_pylist()) for name in table.column_names}


def test_csvUploadKeepsMissingLikeWordsAsTextAndBlankIdsAsIntegers(loader):
    csv = b"id,offer\n1,None\n2,NA\n,NULL\n4,N/A\n5,nan\n6,\n7,Offer A\n"

    asyncio.run(loader.loadCsvData(PROJECT, [_upload(csv)]))

    columns = _storedColumns(loader, "sales")
    assert columns["offer"] == ("string", WORDS + [None, "Offer A"])
    assert columns["id"] == ("int64", [1, 2, None, 4, 5, 6, 7])


def test_excelUploadKeepsMissingLikeWordsAsTextAndBlankIdsAsIntegers(loader):
    book = io.BytesIO()
    pd.DataFrame({"id": [1, 2, None, 4, 5, 6, 7], "offer": WORDS + [None, "Offer A"]}).to_excel(book, sheet_name="Q1", index=False)

    asyncio.run(loader.loadExcelData(PROJECT, [_upload(book.getvalue(), "book.xlsx")]))

    columns = _storedColumns(loader, "book_Q1")
    assert columns["offer"] == ("string", WORDS + [None, "Offer A"])
    assert columns["id"] == ("int64", [1, 2, None, 4, 5, 6, 7])


def test_missingLikeWordsInANumberOrDateColumnStillMeanMissing(loader):
    csv = b"amount,price,day\n1,1.5,2024-01-02\nNA,NULL,NA\n3,2.5,2024-01-04\n"

    asyncio.run(loader.loadCsvData(PROJECT, [_upload(csv)]))

    columns = _storedColumns(loader, "sales")
    assert columns["amount"] == ("int64", [1, None, 3])
    assert columns["price"] == ("double", [1.5, None, 2.5])
    assert columns["day"][0].startswith("timestamp") and columns["day"][1][1] is None


def test_aColumnOfOnlyAMissingLikeWordStaysText(loader):
    asyncio.run(loader.loadCsvData(PROJECT, [_upload(b"region,n\nNA,1\nNA,2\n")]))

    assert _storedColumns(loader, "sales")["region"] == ("string", ["NA", "NA"])


def test_extractedTablesKeepWordsAndWholeNumbers():
    """PDF and Photo-to-Data tables reach storage through the same clean-up as uploads."""
    frame = pd.DataFrame({"offer": ["None", None, "Offer A"], "id": ["13", None, "14"], "mixed": [1, "None", "x"], "gap": [1, "", "x"]})

    cleaned = DataLoadService._sanitizeDfForParquet(frame)

    assert cleaned["offer"].tolist()[0] == "None" and pd.isna(cleaned["offer"][1])
    assert str(cleaned["id"].dtype) == "Int64" and cleaned["id"].tolist() == [13, pd.NA, 14]
    assert cleaned["mixed"].tolist() == ["1", "None", "x"]
    assert cleaned["gap"].tolist() == ["1", "", "x"]


def test_dashboardColumnTypesListNullableIdsAsNumbersAndEachTextValueOnce(monkeypatch):
    import api.services.dashboardService as dashboard

    data = storedTables.writeStoredTable(
        pd.DataFrame({"id": pd.array([1, None, 3], dtype="Int64"), "empty": pd.array([None, None, None], dtype="Int64"), "offer": ["None", None, "A"], "uid": pd.array([1, None, 9], dtype="UInt64")}),
        PROJECT, "sales",
    )
    monkeypatch.setattr(dashboard, "readTableBytes", lambda p, t: data)

    assert dashboard.dashboardService._getDataTypes(PROJECT, "sales") == [
        {"columnName": "id", "type": "int64", "min": 1, "max": 3},
        {"columnName": "empty", "type": "int64", "min": None, "max": None},
        {"columnName": "offer", "type": "object", "uniqueValues": ["None", "A"]},
        {"columnName": "uid", "type": "int64", "min": 1, "max": 9},
    ]


def test_wholeNumbersPastTwoToThe53KeepTheirDecimals():
    """A float past 2**53 may already have lost its last digits, so it is not presented as an exact integer."""
    cleaned = DataLoadService._sanitizeDfForParquet(pd.DataFrame({"small": [2.0**53, None], "big": [2.0**53 + 2, None]}))

    assert str(cleaned["small"].dtype) == "Int64" and str(cleaned["big"].dtype) == "float64"
