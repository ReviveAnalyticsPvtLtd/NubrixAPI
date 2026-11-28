"""Stored Parquet tables: the marker, the bounded footer check, the API's writer, and reads in a limited child.

Why: the API only decodes a stored table in its own process when the table
carries a marker that only this API can write for that project and table, and
only after its footer has been read within a fixed size. Anything else is read
elsewhere. The footer and marker checks return None/False rather than raising,
so a bad file can never break the request path.

A run's output is rewritten by `normaliseRunOutput` in a limited child before it
can be stored, and an unmarked table is decoded by the `readUntrusted*`
functions in a limited child too: a Parquet file can decode to far more memory
than its size, so neither is decoded in the API's own process.

`decodeStoredTable`, `readStoredTablePage`, `storedTableInfo` and `storedTableSchema` are the only way
API code decodes a stored table: they pick between the two.
"""

import hmac
import io
import json
import math
import os
import tempfile
from collections.abc import Iterable
from hashlib import sha256

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from utils.logger import logger
from utils.sandboxLimits import _formatBytes, _readBool, _readInt, currentRunLimits
from utils.sandboxSlots import SandboxBusyError, requireHeadroom

MARKER_KEY = b"nubrix.stored-table"
MAX_INPROCESS_FOOTER_BYTES = 1 << 20
# The longest footer fetched for the reader child. A file states its own footer length, so this is what stops a file
# built for it from being fetched whole; no writer the API has used comes near it.
MAX_UNTRUSTED_FOOTER_BYTES = 64 * 1024 * 1024
_MAX_FOOTER_CONTAINER = 100_000
_DEFAULT_MAX_DECODED_BYTES = 2147483648
_DEFAULT_READER_MEMORY_BYTES = 4294967296
_MARKER_DOMAIN = b"nubrix stored-table marker v1"
_PARQUET_MAGIC = b"PAR1"
# How every stored table is written: by the API's writers and by the normaliser.
WRITE_SETTINGS = {"compression": "zstd", "data_page_size": 1 << 20}
ROW_GROUP_ROWS = 1_048_576
# A child's own refusal of a table over the decoded-size limit. No runtime here exits with it: Python exits 1 for an
# uncaught error, 2 for a usage error and 120 when flushing fails, MSVC's abort() exits 3, shells use 126, 127 and
# 128 + n, and a limit that ends the child gives a signal. So only the launcher's own size check exits with this.
EXIT_TOO_LARGE = 42
NORMALISE_BATCH_ROWS = 65536
_MAX_PANDAS_METADATA_BYTES = 64 * 1024
# An info answer is a schema, a shape and one row, so it has its own cap whatever the decoded-size limit is. A schema
# answer is only the schema, so it has the same cap.
MAX_INFO_ANSWER_BYTES = 4 * 1024 * 1024
_SMALL_ANSWER_OPS = {"info", "schema"}
MAX_SAMPLE_CHARS = 64 * 1024
# One value of the sample row saved in metadata, which every chart prompt carries.
MAX_SAMPLE_VALUE_CHARS = 200
# Carries a page's row count from the reader child; the parent removes it.
PAGE_ROWS_KEY = b"nubrix.reader.total-rows"
_NORMALISE_LAUNCHER = "normalise_launcher.py"
_READER_LAUNCHER = "table_reader_launcher.py"
_NORMALISE_TIMEOUT_SECONDS = 120
_READER_TIMEOUT_SECONDS = 60
_STDERR_TAIL_CHARS = 2000
_INFO_KEYS = {"columns", "rows", "cols", "sample", "sampleFailed", "sampleValues"}
_SAVE_FAILED = "The transformation's result could not be read safely."
_READ_FAILED = "This table could not be read safely."
TOO_LARGE_CODE = "TABLE_TOO_LARGE"
UNREADABLE_CODE = "TABLE_UNREADABLE"
# How much of a stored file's end is read first for its footer, as Arrow itself reads it.
_TAIL_READ_BYTES = 64 * 1024
_PAGE_BATCH_ROWS = 8192

_missingKeyWarned = False


class TableTooLargeError(ValueError):
    """The table would decode to more than STORED_TABLE_MAX_DECODED_BYTES."""


class TableUnreadableError(ValueError):
    """The table could not be read safely."""


def maxDecodedBytes() -> int:
    """Largest decoded table the API stores or opens. 0 means no limit."""
    return _readInt("STORED_TABLE_MAX_DECODED_BYTES", _DEFAULT_MAX_DECODED_BYTES)


def normaliseEnabled() -> bool:
    """Whether stored tables are rewritten and trusted by marker (1) or not (0)."""
    return _readBool("STORED_TABLE_NORMALISE", True)


def tableMarker(projectId: str, tableName: str) -> bytes:
    """The marker for one table, or b"" when the service key is not configured.

    Without the key nothing can be marked, so no table is ever treated as
    marked; writers then write plain tables and reads take the bounded path.
    """
    global _missingKeyWarned
    key = os.environ.get("SUPABASE_KEY", "")
    if not key:
        if not _missingKeyWarned:
            _missingKeyWarned = True
            logger.warning("SUPABASE_KEY is not set: stored tables are written without a marker.")
        return b""
    derived = hmac.new(key.encode(), _MARKER_DOMAIN, sha256).digest()
    message = f"v1|{projectId}|{tableName}".encode()
    return hmac.new(derived, message, sha256).hexdigest().encode()


def readFooter(data: bytes) -> "pq.FileMetaData | None":
    """Parse a Parquet footer of at most 1 MiB. None for anything else."""
    try:
        size = len(data)
        if size < 12 or data[:4] != _PARQUET_MAGIC or data[-4:] != _PARQUET_MAGIC:
            return None
        footerLength = int.from_bytes(data[-8:-4], "little")
        if footerLength == 0 or footerLength > MAX_INPROCESS_FOOTER_BYTES or footerLength > size - 12:
            return None
        parquetFile = pq.ParquetFile(
            pa.BufferReader(data),
            thrift_string_size_limit=MAX_INPROCESS_FOOTER_BYTES,
            thrift_container_size_limit=_MAX_FOOTER_CONTAINER,
        )
        return parquetFile.metadata
    except Exception:
        return None


def markerIsValid(metadata: "pq.FileMetaData", projectId: str, tableName: str) -> bool:
    """True when the file carries this table's marker. Never raises."""
    try:
        if not normaliseEnabled():
            return False
        expected = tableMarker(projectId, tableName)
        if not expected:
            return False
        found = (metadata.metadata or {}).get(MARKER_KEY)
        if not isinstance(found, bytes):
            return False
        return hmac.compare_digest(found, expected)
    except Exception:
        return False


def encodedUncompressedBytes(metadata: "pq.FileMetaData") -> int:
    """Sum of the uncompressed size of every column chunk in every row group."""
    return sum(
        metadata.row_group(group).column(column).total_uncompressed_size
        for group in range(metadata.num_row_groups)
        for column in range(metadata.num_columns)
    )


def _markedTable(table: "pa.Table | pd.DataFrame", projectId: str, tableName: str) -> "pa.Table":
    """The table to store: size-checked, with this table's marker and no metadata from the input.

    The schema metadata is replaced, so a marker or other metadata carried by the input is dropped. For a
    DataFrame, the pandas entry is the one built here from the frame itself, which keeps nullable dtypes
    round-tripping. Raises TableTooLargeError for a table over STORED_TABLE_MAX_DECODED_BYTES.
    """
    pandasMetadata = None
    if isinstance(table, pd.DataFrame):
        table = pa.Table.from_pandas(table, preserve_index=False)
        pandasMetadata = (table.schema.metadata or {}).get(b"pandas")
    limit = maxDecodedBytes()
    if limit and table.nbytes > limit:
        raise TableTooLargeError(f"Table is {table.nbytes} bytes decoded, over the limit of {limit}.")
    metadata: dict[bytes, bytes] = {}
    if pandasMetadata is not None:
        metadata[b"pandas"] = pandasMetadata
    marker = tableMarker(projectId, tableName)
    if marker:
        metadata[MARKER_KEY] = marker
    return table.replace_schema_metadata(metadata)


def writeStoredTable(table: "pa.Table | pd.DataFrame", projectId: str, tableName: str) -> bytes:
    """Serialise a table with this table's marker, in small pages and row groups."""
    table = _markedTable(table, projectId, tableName)
    sink = io.BytesIO()
    pq.write_table(table, sink, **WRITE_SETTINGS, row_group_size=ROW_GROUP_ROWS)
    return sink.getvalue()


def writeStoredTableToPath(table: "pa.Table | pd.DataFrame", projectId: str, tableName: str, path: str) -> None:
    """`writeStoredTable` into a file, for writers that upload from a path. Nothing is written for a refused table."""
    table = _markedTable(table, projectId, tableName)
    pq.write_table(table, path, **WRITE_SETTINGS, row_group_size=ROW_GROUP_ROWS)


def _unifiedType(types: list) -> "pa.DataType":
    """One type for a column's chunk types: widened where Arrow can, else string. A column that is only null is string."""
    try:
        unified = pa.unify_schemas([pa.schema([("c", t)]) for t in types], promote_options="permissive").field("c").type
    except (pa.ArrowTypeError, pa.ArrowInvalid):
        return pa.string()
    return pa.string() if pa.types.is_null(unified) else unified


def _toType(column: "pa.ChunkedArray", target: "pa.DataType") -> "pa.ChunkedArray":
    if column.type == target:
        return column
    try:
        return column.cast(target)
    except (pa.ArrowInvalid, pa.ArrowNotImplementedError, pa.ArrowTypeError):
        if pa.types.is_string(target):  # nested or binary values Arrow will not cast
            return pa.chunked_array([pa.array([None if v is None else str(v) for v in column.to_pylist()], target)])
        # A big int widened to double loses precision, which the safe cast refuses; the unified type is deliberate.
        return column.cast(target, safe=False)


def _chunkTable(chunk: "pd.DataFrame") -> "pa.Table":
    """The chunk as Arrow. A column mixing types inside the chunk (ints and strings) becomes strings, nulls kept."""
    try:
        return pa.Table.from_pandas(chunk, preserve_index=False)
    except (pa.ArrowInvalid, pa.ArrowTypeError):
        chunk = chunk.copy()
        for name in chunk.columns[chunk.dtypes == object]:
            try:
                pa.array(chunk[name])
            except (pa.ArrowInvalid, pa.ArrowTypeError):
                chunk[name] = chunk[name].map(lambda v: None if v is None or (not isinstance(v, (list, dict, tuple)) and pd.isna(v)) else str(v))
        return pa.Table.from_pandas(chunk, preserve_index=False)


def writeStoredChunksToPath(chunks: "Iterable[pd.DataFrame]", projectId: str, tableName: str, path: str) -> tuple[int, int]:
    """Write DataFrame chunks as one stored table at `path`; returns (rows, columns).

    Memory is bounded by one chunk: each chunk is spilled to a part file, the column types are unified across the
    parts, then the parts are copied into one file with this table's marker. Raises TableTooLargeError once the
    decoded bytes pass STORED_TABLE_MAX_DECODED_BYTES. `path` and the part files are removed on any error.
    """
    limit = maxDecodedBytes()
    total = 0
    with tempfile.TemporaryDirectory(prefix="stored-chunks-") as folder:
        try:
            parts = []
            for chunk in chunks:
                table = _chunkTable(chunk)
                total += table.nbytes
                if limit and total > limit:
                    raise TableTooLargeError(f"Table is over {total} bytes decoded, over the limit of {limit}.")
                parts.append(os.path.join(folder, f"part-{len(parts)}.parquet"))
                pq.write_table(table, parts[-1], **WRITE_SETTINGS, row_group_size=ROW_GROUP_ROWS)
            schemas = [pq.read_schema(part) for part in parts]
            types: dict[str, list] = {}
            for schema in schemas:
                for field in schema:
                    types.setdefault(field.name, []).append(field.type)
            schema = pa.schema([(name, _unifiedType(found)) for name, found in types.items()])
            metadata: dict[bytes, bytes] = {}
            pandasMetadata = (schemas[0].metadata or {}).get(b"pandas") if schemas else None
            # Pandas metadata describes the first chunk's columns, so it is kept only while they are all still true.
            if pandasMetadata is not None and all(s.remove_metadata().equals(schema) for s in schemas):
                metadata[b"pandas"] = pandasMetadata
            marker = tableMarker(projectId, tableName)
            if marker:
                metadata[MARKER_KEY] = marker
            rows = 0
            with pq.ParquetWriter(path, schema.with_metadata(metadata), **WRITE_SETTINGS) as writer:
                for part in parts:
                    table = pq.read_table(part)
                    columns = [
                        _toType(table.column(f.name), f.type) if f.name in table.column_names else pa.nulls(table.num_rows, f.type)
                        for f in schema
                    ]
                    rows += table.num_rows
                    writer.write_table(pa.Table.from_arrays(columns, schema=schema), row_group_size=ROW_GROUP_ROWS)
            # Readers refuse on the footer's size, which string widening can push over after the input check passed.
            if limit and encodedUncompressedBytes(pq.read_metadata(path)) > limit:
                raise TableTooLargeError(f"Stored table is over the limit of {limit} bytes decoded.")
            return rows, len(schema)
        except BaseException:
            if os.path.exists(path):
                os.remove(path)
            raise


def readerMemoryBytes() -> int:
    """Memory (RLIMIT_DATA) of the child that reads an unmarked table. 0 decodes in this process instead."""
    return _readInt("TABLE_READER_MEMORY_BYTES", _DEFAULT_READER_MEMORY_BYTES)


def trustedPandasMetadata(schema: "pa.Schema") -> bytes | None:
    """The schema's pandas entry, re-serialised, or None when it is not one an honest table would carry.

    It is kept only as a JSON object of at most 64 KiB whose columns all name fields of this schema. It lets
    nullable dtypes such as Int64 read back as they were written.
    """
    try:
        raw = (schema.metadata or {}).get(b"pandas")
        if raw is None or len(raw) > _MAX_PANDAS_METADATA_BYTES:
            return None
        parsed = json.loads(raw)
        if not isinstance(parsed, dict) or not isinstance(parsed.get("columns"), list):
            return None
        names = set(schema.names)
        for column in parsed["columns"]:
            name = column.get("field_name", column.get("name")) if isinstance(column, dict) else None
            if not isinstance(name, str) or name not in names:
                return None
        return json.dumps(parsed).encode()
    except Exception:
        return None


def _tooLargeToOpen(limit: int) -> TableTooLargeError:
    return TableTooLargeError(f"This table is too large to open (over {_formatBytes(limit)}).")


def _source(data: "bytes | str"):
    """A path is opened by pyarrow; bytes are read from memory."""
    return pa.BufferReader(data) if isinstance(data, (bytes, bytearray, memoryview)) else data


def _overDecodedLimit(metadata: "pq.FileMetaData", limit: int) -> bool:
    """Whether the whole table is over `limit` bytes encoded and uncompressed (0 means no limit)."""
    return bool(limit) and encodedUncompressedBytes(metadata) > limit


def plainType(dataType: "pa.DataType") -> "pa.DataType":
    """`dataType` with every dictionary, at any depth, replaced by its value type."""
    if pa.types.is_dictionary(dataType):
        return plainType(dataType.value_type)
    if pa.types.is_large_list(dataType):
        return pa.large_list(dataType.value_field.with_type(plainType(dataType.value_type)))
    if pa.types.is_fixed_size_list(dataType):
        return pa.list_(dataType.value_field.with_type(plainType(dataType.value_type)), dataType.list_size)
    if pa.types.is_list(dataType):
        return pa.list_(dataType.value_field.with_type(plainType(dataType.value_type)))
    if pa.types.is_map(dataType):
        return pa.map_(
            dataType.key_field.with_type(plainType(dataType.key_type)),
            dataType.item_field.with_type(plainType(dataType.item_type)),
            dataType.keys_sorted,
        )
    if pa.types.is_struct(dataType):
        return pa.struct([dataType.field(i).with_type(plainType(dataType.field(i).type)) for i in range(dataType.num_fields)])
    return dataType


def hasDictionary(dataType: "pa.DataType") -> bool:
    """Whether a dictionary appears anywhere in `dataType`, including inside any nested or extension type."""
    if pa.types.is_dictionary(dataType):
        return True
    if isinstance(dataType, pa.BaseExtensionType):
        return hasDictionary(dataType.storage_type)
    return any(hasDictionary(dataType.field(i).type) for i in range(dataType.num_fields))


def decodeTable(data: "bytes | str", limit: int) -> "pa.Table":
    """Decode a whole table after the decoded-size check on its footer."""
    with pq.ParquetFile(_source(data)) as parquet:
        metadata = parquet.metadata
    if _overDecodedLimit(metadata, limit):
        raise _tooLargeToOpen(limit)
    return pq.read_table(_source(data))


def _pageBatches(parquet, rowGroups: list, firstRow: int, offset: int, limit: int) -> list:
    """Decode only up to the end of the page. pandas writes a million rows as one row group."""
    batches, batchStart = [], firstRow
    for batch in parquet.iter_batches(batch_size=_PAGE_BATCH_ROWS, row_groups=rowGroups):
        batchEnd = batchStart + batch.num_rows
        if batchEnd > offset:
            start = max(offset, batchStart)
            batches.append(batch.slice(start - batchStart, offset + limit - start))
        batchStart = batchEnd
        if batchStart >= offset + limit:
            break
    return batches


def _readPage(parquet: "pq.ParquetFile", offset: int, limit: int) -> "pa.Table":
    """The rows `offset` to `offset + limit`, decoding only the row groups that hold them."""
    metadata = parquet.metadata
    rowGroups, firstRow, nextRow = [], offset, 0
    for index in range(metadata.num_row_groups):
        groupRows = metadata.row_group(index).num_rows
        if nextRow < offset + limit and nextRow + groupRows > offset:
            if not rowGroups:
                firstRow = nextRow
            rowGroups.append(index)
        nextRow += groupRows
    batches = _pageBatches(parquet, rowGroups, firstRow, offset, limit)
    return pa.Table.from_batches(batches, schema=parquet.schema_arrow)


def decodePage(data: "bytes | str", offset: int, limit: int, maxDecoded: int) -> tuple["pa.Table", int]:
    """Decode the rows `offset` to `offset + limit` and return them with the table's row count.

    The whole table is checked against `maxDecoded` first, as for `decodeTable`; then only the row groups holding the
    page are decoded, as the data grid reads them.
    """
    with pq.ParquetFile(_source(data)) as parquet:
        metadata = parquet.metadata
        if _overDecodedLimit(metadata, maxDecoded):
            raise _tooLargeToOpen(maxDecoded)
        return _readPage(parquet, offset, limit), metadata.num_rows


def plainSchema(schema: "pa.Schema") -> "pa.Schema":
    """`schema` with every type passed through `plainType` and no schema or field metadata."""
    return pa.schema([pa.field(field.name, plainType(field.type), field.nullable) for field in schema])


def tableSchema(data: "bytes | str", maxDecoded: int) -> "pa.Schema":
    """The table's Arrow schema from its footer, as `plainSchema`; nothing is decoded.

    A table over `maxDecoded` is refused as `decodeTable` refuses it, so a schema read answers as a decode would.
    """
    with pq.ParquetFile(_source(data)) as parquet:
        metadata = parquet.metadata
        schema = parquet.schema_arrow
    if _overDecodedLimit(metadata, maxDecoded):
        raise _tooLargeToOpen(maxDecoded)
    return plainSchema(schema)


def _sampleValues(batch) -> dict | None:
    """A batch's first row as JSON scalars, each cut to MAX_SAMPLE_VALUE_CHARS and all of them to MAX_SAMPLE_CHARS."""
    if not batch.num_rows:
        return None
    values, left = {}, MAX_SAMPLE_CHARS
    for field, column in zip(batch.schema, batch.columns):
        try:
            value = column[0].as_py()
            if isinstance(value, float) and not math.isfinite(value):
                value = None
            elif value is not None and not isinstance(value, (bool, int, float)):
                value = str(value)[:MAX_SAMPLE_VALUE_CHARS]
        except Exception:  # A value Python can't hold, such as a date past year 9999.
            continue
        left -= len(field.name) + len(str(value))
        if left < 0:
            break
        values[field.name] = value
    return values


def tableInfo(data: "bytes | str", maxDecoded: int) -> dict:
    """Columns, shape and a one-row sample, as metadata generation reads them.

    The shape comes from the footer. A table over `maxDecoded` gets no sample (sampleFailed, as when the sample can't
    be read), and nothing is decoded for it.
    """
    with pq.ParquetFile(_source(data)) as parquet:
        metadata = parquet.metadata
        info = {
            "columns": [[field.name, str(field.type)] for field in parquet.schema_arrow],
            "rows": int(metadata.num_rows),
            "cols": int(metadata.num_columns),
            "sample": None,
            "sampleFailed": False,
            "sampleValues": None,
        }
        if _overDecodedLimit(metadata, maxDecoded):
            info["sampleFailed"] = True
            return info
        try:
            sample = next(parquet.iter_batches(batch_size=1), None)
            if sample is not None:
                info["sample"] = sample.to_pandas().to_string()
                info["sampleValues"] = _sampleValues(sample)
        except Exception:
            info["sampleFailed"] = True
        return info


def _logChildFailure(what: str, projectId: str, tableName: str, result=None, error: BaseException | None = None) -> None:
    """Keep what the child said for us. It never reaches the user's copy."""
    if result is not None:
        detail = f"exit {result.returncode}, stopped {result.stopped!r}, stderr: {result.stderr[-_STDERR_TAIL_CHARS:]}"
    else:
        detail = f"{type(error).__name__}: {str(error)[-_STDERR_TAIL_CHARS:]}"
    logger.warning(f"{what} failed for table {tableName!r} in project {projectId}: {detail}")


def _logTooLarge(what: str, projectId: str, tableName: str, limit: int) -> None:
    logger.warning(f"{what} refused table {tableName!r} in project {projectId}: over {limit} bytes.")


def normaliseRunOutput(projectId: str, tableName: str, parquetBytes: bytes) -> bytes:
    """Rewrite a run's Parquet output in a limited child, with this table's marker and no metadata from the input.

    The child streams the input and refuses it once its decoded batches pass STORED_TABLE_MAX_DECODED_BYTES, so a
    file built to expand never reaches this process. Only the marker value is passed, never the key behind it.
    A failure of the child or its answer is a ValueError carrying the user's copy. SandboxBusyError and errors of the
    sandbox itself (no free uid, a uid that could not be cleared, a TypeError) propagate unchanged, as they do for
    code runs. With STORED_TABLE_NORMALISE=0 the bytes are returned as they are.
    """
    if not normaliseEnabled():
        return parquetBytes
    from utils import sandboxRunner

    limit = maxDecodedBytes()
    # The output is stored as it comes back, so it gets the cap the run's own output had.
    cap = sandboxRunner._MAX_RESULT_BYTES
    request = {"marker": tableMarker(projectId, tableName).decode("ascii"), "maxDecodedBytes": limit}
    what = "Normalising a run's output"
    try:
        result = sandboxRunner.runTrustedSandbox(_NORMALISE_LAUNCHER, projectId, parquetBytes, request, _NORMALISE_TIMEOUT_SECONDS, cap)
    except SandboxBusyError:
        raise
    except sandboxRunner.ResultTooLargeError as error:
        _logTooLarge(what, projectId, tableName, cap)
        raise ValueError(f"The transformation's result is too large to save (over {_formatBytes(cap)}).") from error
    except (ValueError, OSError) as error:
        _logChildFailure(what, projectId, tableName, error=error)
        raise ValueError(_SAVE_FAILED) from error
    if result.returncode == EXIT_TOO_LARGE and not result.stopped and limit:
        _logTooLarge(what, projectId, tableName, limit)
        raise ValueError(f"The transformation's result is too large to save (over {_formatBytes(limit)}).")
    if result.returncode != 0 or result.stopped or result.resultBytes is None:
        _logChildFailure(what, projectId, tableName, result=result)
        raise ValueError(_SAVE_FAILED)
    return result.resultBytes


def _readInChild(projectId: str, tableName: str, data: bytes, request: dict, leaveHeadroom: bool = False) -> bytes:
    """Run the reader child on `data` and return its answer, mapping every failure to the user's copy.

    `leaveHeadroom` takes the sandbox slot only without waiting and with slots to spare, else raises SandboxBusyError.
    """
    from utils import sandboxRunner

    limit = maxDecodedBytes()
    isSmall = request["op"] in _SMALL_ANSWER_OPS
    # With the decoded-size limit off, the answer is bounded by what the child can hold, never below the default limit.
    cap = MAX_INFO_ANSWER_BYTES if isSmall else limit or max(readerMemoryBytes(), _DEFAULT_MAX_DECODED_BYTES)
    limits = currentRunLimits(maxProcessMemory=readerMemoryBytes())
    what = f"Reading a table ({request['op']})"
    try:
        result = sandboxRunner.runTrustedSandbox(
            _READER_LAUNCHER, projectId, data, {**request, "maxDecodedBytes": limit}, _READER_TIMEOUT_SECONDS, cap, limits=limits,
            **({"leaveHeadroom": True} if leaveHeadroom else {}),
        )
    except SandboxBusyError:
        raise
    except sandboxRunner.ResultTooLargeError as error:
        if isSmall:  # An info or schema answer that big is not one tableInfo or tableSchema builds.
            _logChildFailure(what, projectId, tableName, error=error)
            raise TableUnreadableError(_READ_FAILED) from error
        _logTooLarge(what, projectId, tableName, cap)
        raise _tooLargeToOpen(cap) from error
    except (ValueError, OSError) as error:
        _logChildFailure(what, projectId, tableName, error=error)
        raise TableUnreadableError(_READ_FAILED) from error
    if result.returncode == EXIT_TOO_LARGE and not result.stopped and limit:
        _logTooLarge(what, projectId, tableName, limit)
        raise _tooLargeToOpen(limit)
    if result.returncode != 0 or result.stopped or result.resultBytes is None:
        _logChildFailure(what, projectId, tableName, result=result)
        raise TableUnreadableError(_READ_FAILED)
    return result.resultBytes


def _ipcTable(projectId: str, tableName: str, answer: bytes) -> "pa.Table":
    """Read the child's IPC answer. A dictionary at any depth would expand here, past the result cap, so it is refused."""
    try:
        with pa.ipc.open_stream(pa.BufferReader(answer)) as reader:
            if any(hasDictionary(field.type) for field in reader.schema):
                raise ValueError("The answer holds a dictionary column.")
            return reader.read_all()
    except Exception as error:
        _logChildFailure("Reading a table's answer", projectId, tableName, error=error)
        raise TableUnreadableError(_READ_FAILED) from error


def _inProcess(what: str, projectId: str, tableName: str, decode):
    """Decode in this process (TABLE_READER_MEMORY_BYTES=0), logging a refusal over the decoded-size limit as the child path does."""
    limit = maxDecodedBytes()
    try:
        return decode(limit)
    except TableTooLargeError:
        _logTooLarge(what, projectId, tableName, limit)
        raise


def readUntrustedTable(projectId: str, tableName: str, data: bytes, leaveHeadroom: bool = False) -> "pa.Table":
    """Decode a whole table that may not be the API's own, in a child limited to TABLE_READER_MEMORY_BYTES.

    Dictionary columns, at any depth, come back decoded and the schema keeps only a valid pandas entry. Raises
    SandboxBusyError unchanged, TableTooLargeError over STORED_TABLE_MAX_DECODED_BYTES and TableUnreadableError for
    anything the child or its answer does wrong. Errors of the sandbox itself (no free uid, a uid that could not be
    cleared, a TypeError) propagate as they do for code runs. With TABLE_READER_MEMORY_BYTES=0 the table is decoded in
    this process as before, after the same size check. With `leaveHeadroom` (a shadow run's read) the child's sandbox slot
    is taken without waiting and only while the sandbox has slots to spare, else SandboxBusyError is raised.
    """
    if not readerMemoryBytes():
        return _inProcess("Reading a table (table)", projectId, tableName, lambda limit: decodeTable(data, limit))
    return _ipcTable(projectId, tableName, _readInChild(projectId, tableName, data, {"op": "table"}, leaveHeadroom))


def readUntrustedPage(projectId: str, tableName: str, data: bytes, offset: int, limit: int) -> tuple["pl.DataFrame", int]:
    """One page of a table that may not be the API's own, and the table's row count, read as `readUntrustedTable` is.

    The whole table is held to STORED_TABLE_MAX_DECODED_BYTES, not just the page. Errors, including the sandbox's own,
    and the revert are as for `readUntrustedTable`.
    """
    import polars as pl

    if not readerMemoryBytes():
        table, totalRows = _inProcess("Reading a table (page)", projectId, tableName, lambda maxDecoded: decodePage(data, offset, limit, maxDecoded))
        return pl.from_arrow(table), totalRows
    answer = _readInChild(projectId, tableName, data, {"op": "page", "offset": int(offset), "limit": int(limit)})
    table = _ipcTable(projectId, tableName, answer)
    metadata = dict(table.schema.metadata or {})
    rows = metadata.pop(PAGE_ROWS_KEY, b"")
    if not rows.isdigit():
        _logChildFailure("Reading a table's page", projectId, tableName, error=ValueError("no row count"))
        raise TableUnreadableError(_READ_FAILED)
    return pl.from_arrow(table.replace_schema_metadata(metadata or None)), int(rows)


def _ipcSchema(projectId: str, tableName: str, answer: bytes) -> "pa.Schema":
    """Read the child's IPC schema answer. A dictionary at any depth is not one `tableSchema` builds, so it is refused."""
    try:
        schema = pa.ipc.read_schema(pa.py_buffer(answer))
        if any(hasDictionary(field.type) for field in schema):
            raise ValueError("The answer holds a dictionary column.")
        return schema
    except Exception as error:
        _logChildFailure("Reading a table's schema", projectId, tableName, error=error)
        raise TableUnreadableError(_READ_FAILED) from error


def readUntrustedSchema(projectId: str, tableName: str, data: bytes, leaveHeadroom: bool = False) -> "pa.Schema":
    """The schema of a table that may not be the API's own, read from its footer in the reader child; nothing is decoded.

    Types are plain (`plainSchema`) and the schema carries no metadata. The answer is capped at MAX_INFO_ANSWER_BYTES;
    a larger one is TableUnreadableError. A table over STORED_TABLE_MAX_DECODED_BYTES is TableTooLargeError, as a
    decode of it would be. Errors, including the sandbox's own, `leaveHeadroom` and the revert (the footer is read in
    this process) are otherwise as for `readUntrustedTable`.
    """
    if not readerMemoryBytes():
        return _inProcess("Reading a table (schema)", projectId, tableName, lambda limit: tableSchema(data, limit))
    return _ipcSchema(projectId, tableName, _readInChild(projectId, tableName, data, {"op": "schema"}, leaveHeadroom))


def _isSampleValues(values) -> bool:
    """Whether the child's sample values have the shape `_sampleValues` builds."""
    return isinstance(values, dict) and all(
        value is None
        or type(value) in (bool, int)
        or (type(value) is float and math.isfinite(value))
        or (type(value) is str and len(value) <= MAX_SAMPLE_VALUE_CHARS)
        for value in values.values()
    )


def _isInfo(info) -> bool:
    """Whether the child's answer has exactly the shape `tableInfo` builds."""
    return (
        isinstance(info, dict)
        and set(info) == _INFO_KEYS
        and isinstance(info["columns"], list)
        and all(isinstance(pair, list) and len(pair) == 2 and all(isinstance(part, str) for part in pair) for pair in info["columns"])
        and all(type(info[key]) is int and info[key] >= 0 for key in ("rows", "cols"))
        and (info["sample"] is None or isinstance(info["sample"], str))
        and isinstance(info["sampleFailed"], bool)
        and (info["sampleValues"] is None or _isSampleValues(info["sampleValues"]))
    )


def readUntrustedInfo(projectId: str, tableName: str, data: bytes) -> dict:
    """Columns, shape and a one-row sample of a table that may not be the API's own, read as `readUntrustedTable` is.

    Returns {"columns": [[name, type], ...], "rows", "cols", "sample": str | None, "sampleFailed": bool,
    "sampleValues": dict | None (the same row as JSON scalars)}: a sample of
    None is a table with no rows, unless sampleFailed says it could not be read. A table over
    STORED_TABLE_MAX_DECODED_BYTES gets its shape and no sample. The child's sample is cut to MAX_SAMPLE_CHARS and its
    answer capped at MAX_INFO_ANSWER_BYTES; a larger answer is TableUnreadableError. Errors, including the sandbox's
    own, and the revert are otherwise as for `readUntrustedTable`.
    """
    if not readerMemoryBytes():
        return tableInfo(data, maxDecodedBytes())
    answer = _readInChild(projectId, tableName, data, {"op": "info"})
    try:
        info = json.loads(answer)
    except Exception:  # Malformed or too deeply nested.
        info = None
    if not _isInfo(info):
        _logChildFailure("Reading a table's info", projectId, tableName, error=ValueError("malformed answer"))
        raise TableUnreadableError(_READ_FAILED)
    return info


# ---- The choke point: the only way API code decodes a stored table ----


def _readTail(tableFile) -> tuple[int, bytes, int] | None:
    """(size, last 64 KiB, footer length) of a seekable stored file that ends as a Parquet file does; None for any other.

    The footer length is the file's own claim, checked only against the file's size. A failed read raises.
    """
    size = tableFile.seek(0, io.SEEK_END)
    if size < 12:
        return None
    tailLength = min(size, _TAIL_READ_BYTES)
    tableFile.seek(size - tailLength)
    tail = tableFile.read(tailLength)
    if len(tail) != tailLength or tail[-4:] != _PARQUET_MAGIC:
        return None
    footerLength = int.from_bytes(tail[-8:-4], "little")
    if footerLength == 0 or footerLength > size - 12:
        return None
    return size, tail, footerLength


def _footerFile(tableFile, size: int, tail: bytes, footerLength: int) -> bytes:
    """The footer as a Parquet file of its own, fetching what `tail` does not hold.

    The footer alone is a file a reader can open: the row groups' offsets are only read when they are decoded.
    """
    if footerLength + 8 <= len(tail):
        return _PARQUET_MAGIC + tail[-(footerLength + 8):]
    tableFile.seek(size - 8 - footerLength)
    return _PARQUET_MAGIC + tableFile.read(footerLength) + tail[-8:]


def readTailFooter(tableFile) -> "pq.FileMetaData | None":
    """Parse the footer of a seekable stored file from its end, as `readFooter` does for whole bytes.

    Reads the last 64 KiB, and then the rest of the footer when it is longer, only for a footer of at most 1 MiB.
    None for anything else; a failed read of the file itself raises.
    """
    found = _readTail(tableFile)
    if found is None or found[2] > MAX_INPROCESS_FOOTER_BYTES:
        return None
    return readFooter(_footerFile(tableFile, *found))


def _trustedFooter(projectId: str, tableName: str, metadata: "pq.FileMetaData | None", what: str) -> "pq.FileMetaData | None":
    """The footer of a table this API wrote, after the decoded-size check; None for a table that is not."""
    if metadata is None or not markerIsValid(metadata, projectId, tableName):
        return None
    limit = maxDecodedBytes()
    if _overDecodedLimit(metadata, limit):
        _logTooLarge(what, projectId, tableName, limit)
        raise _tooLargeToOpen(limit)
    return metadata


def decodeStoredTable(projectId: str, tableName: str, data: bytes, leaveHeadroom: bool = False) -> "pa.Table":
    """Decode a stored table: in this process when the API wrote it, else in the reader child.

    Raises TableTooLargeError over STORED_TABLE_MAX_DECODED_BYTES, and whatever `readUntrustedTable` raises.
    `leaveHeadroom` only matters for the reader child, as in `readUntrustedTable`.
    """
    if _trustedFooter(projectId, tableName, readFooter(data), "Reading a table (table)") is not None:
        return pq.read_table(pa.BufferReader(data))
    return readUntrustedTable(projectId, tableName, data, leaveHeadroom) if leaveHeadroom else readUntrustedTable(projectId, tableName, data)


def readStoredTablePage(projectId: str, tableName: str, offset: int, limit: int) -> tuple["pl.DataFrame", int]:
    """One page of a stored table and its row count, for the data grid.

    A table the API wrote is read as before: its footer and only the row groups holding the page, by ranged reads.
    Any other table is downloaded and read by `readUntrustedPage`. Raises as `decodeStoredTable` does, and
    StorageReadError when storage fails.
    """
    import polars as pl

    from utils.projectStorage import openTableFile, readTableBytes

    what = "Reading a table (page)"
    with openTableFile(projectId, tableName) as tableFile:
        metadata = _trustedFooter(projectId, tableName, readTailFooter(tableFile), what)
        if metadata is not None:
            with pq.ParquetFile(tableFile, pre_buffer=True, metadata=metadata) as parquet:
                return pl.from_arrow(_readPage(parquet, offset, limit)), metadata.num_rows
    return readUntrustedPage(projectId, tableName, readTableBytes(projectId, tableName), offset, limit)


def storedTableSchema(projectId: str, tableName: str, leaveHeadroom: bool = False) -> "pa.Schema":
    """A stored table's Arrow schema, for the chart generator's grounding; the table itself is never decoded here.

    Only the footer is ever fetched, by ranged reads, never the whole object: every chart thread reads the schema of
    every table it may use, and a table can be far larger than a worker should hold. A table the API wrote has its
    footer parsed here, as the data grid does. Any other table's footer goes to `readUntrustedSchema` in the reader
    child, as a Parquet file of its own, and so does a footer too long to parse here (it cannot show its marker). The
    file says how long its footer is, so one over `MAX_UNTRUSTED_FOOTER_BYTES` is refused unread, and so is a file
    that does not end as a Parquet file does (both TableUnreadableError). Either way every type is plain (`plainType`)
    and there is no metadata, as the reader child's decode gives them. Raises as `decodeStoredTable` does, and
    StorageReadError when storage fails. `leaveHeadroom` only matters for the reader child, as in `readUntrustedTable`.
    """
    from utils.projectStorage import openTableFile

    what = "Reading a table (schema)"
    with openTableFile(projectId, tableName) as tableFile:
        found = _readTail(tableFile)
        if found is None:
            _logChildFailure(what, projectId, tableName, error=ValueError("The file does not end as a Parquet file does."))
            raise TableUnreadableError(_READ_FAILED)
        footerLength = found[2]
        footer = None
        if footerLength <= MAX_INPROCESS_FOOTER_BYTES:
            footer = _footerFile(tableFile, *found)
            metadata = _trustedFooter(projectId, tableName, readFooter(footer), what)
            if metadata is not None:
                return plainSchema(metadata.schema.to_arrow_schema())
        if footerLength > MAX_UNTRUSTED_FOOTER_BYTES:
            _logTooLarge(what + ", its footer", projectId, tableName, MAX_UNTRUSTED_FOOTER_BYTES)
            raise TableUnreadableError(_READ_FAILED)
        if leaveHeadroom and readerMemoryBytes():
            # Refuse before fetching a long footer: the reader child would refuse the same way, but only once it is here.
            requireHeadroom(os.environ.get("SANDBOX_RUN_ROOT"), currentRunLimits().maxConcurrentRuns)
        if footer is None:
            footer = _footerFile(tableFile, *found)
    return readUntrustedSchema(projectId, tableName, footer, leaveHeadroom) if leaveHeadroom else readUntrustedSchema(projectId, tableName, footer)


def storedTableInfo(projectId: str, tableName: str, data: bytes) -> dict:
    """Columns, shape and a one-row sample of a stored table, in the shape `readUntrustedInfo` returns.

    A table the API wrote is read in this process; any other in the reader child. A table over
    STORED_TABLE_MAX_DECODED_BYTES gets its shape and no sample either way.
    """
    metadata = readFooter(data)
    if metadata is not None and markerIsValid(metadata, projectId, tableName):
        return tableInfo(data, maxDecodedBytes())
    return readUntrustedInfo(projectId, tableName, data)


def tableReadException(error: BaseException) -> "CustomException | None":
    """The answer for a refused stored-table read, or None for any other error.

    Callers whose broad `except` turns errors into a generic 500 use it first, so a busy sandbox stays a 503 retry,
    a table over the limit a 413, an unreadable table a 422, and a CustomException made below them stays as it was.
    """
    from utils.exceptionHandler import CustomException
    from utils.sandboxSlots import BUSY_CODE, BUSY_MESSAGE

    if isinstance(error, CustomException):
        return error
    if isinstance(error, SandboxBusyError):
        return CustomException(error, statusCode=503, uiMessage=BUSY_MESSAGE, errorCode=BUSY_CODE)
    if isinstance(error, TableTooLargeError):
        return CustomException(error, statusCode=413, uiMessage=str(error), errorCode=TOO_LARGE_CODE)
    if isinstance(error, TableUnreadableError):
        return CustomException(error, statusCode=422, uiMessage=str(error), errorCode=UNREADABLE_CODE)
    return None


def tableWriteException(error: BaseException) -> "CustomException | None":
    """The answer for a table the API refused to store, or None for any other error.

    Separate from `tableReadException`: the writer's own message is internal text, so the user's copy is built here.
    """
    from utils.exceptionHandler import CustomException

    if isinstance(error, TableTooLargeError):
        limit = _formatBytes(maxDecodedBytes())
        return CustomException(error, statusCode=413, uiMessage=f"This table is too large to load (over {limit}).", errorCode=TOO_LARGE_CODE)
    return None
