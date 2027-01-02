"""
scanDrafts.py

Pure logic of a photo-to-data batch: turning read pages into one draft table, and checking and preparing
the table the user confirms. No storage, no LLM, so every rule here is tested directly.
"""

__all__ = [
    "ConfirmRefused", "DraftOutcome", "MAX_ROWS", "MOSTLY_UNREAD", "REVIEW_WITHIN_SECONDS",
    "buildDraft", "confirmFrame", "mostlyDoubtful", "otherRegister", "pageFindings", "photoSharpness", "pageRows",
    "placeholderText", "reviewAnswer", "reviewSecondsLeft", "validateConfirm",
]

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from difflib import SequenceMatcher

import pandas as pd

MAX_ROWS = 5000
MAX_COLUMNS = 100
MOSTLY_UNREAD = "We couldn't clearly read most of these pages. Try rescanning them in better light."
_PLACEHOLDER = "Page {n} could not be read. Rescan it or type its rows in."
_EMPTY_MARKERS = {"", "—", "–", "-"}
# 420/-, Rs. 1,250/=, ₹ 99, 1½: the currency before and the "/-" after are how registers write whole rupees
_NUMBER = re.compile(r"(?:₹|rs\.?|inr)?\s*([-+]?)(\d[\d,]*(?:\.\d+)?)?\s*([½¼¾])?\s*(?:/-|/=)?", re.IGNORECASE)
_FRACTION = {"½": 0.5, "¼": 0.25, "¾": 0.75}
_DITTO = {'"', '""', "''", ",,", "\u3003", "\u201c", "\u201d", "\u2033", "do", "do.", "-do-"}  # compared casefolded
# 1.000, 12.400/-, Rs. 1.25.000: a thousands comma that looks like a dot, or written as one; stored, it would be 1 or 12.4
_DOTTED_THOUSANDS = re.compile(r"(?:₹|rs\.?|inr)?\s*[1-9]\d{0,2}(?:\.\d{2})*\.\d{3}\s*(?:/-|/=)?", re.IGNORECASE)
_DAY_FIRST = re.compile(r"(\d{1,2})[/.-](\d{1,2})[/.-](\d{2}|\d{4})")
_LEADING_ZERO = re.compile(r"0\d+")  # 007, 05: a code or a count written with its zeros, kept as text
REVIEW_WITHIN_SECONDS = 300  # from the moment the draft is ready; after that nobody waits for the review any more
_REASON_LENGTH = 160
_LOOK = "Check this {} against the photo."  # instead of a reason that says what the photo shows: the model often invents that
_LOST_ROW = "One or more rows may be missing {}. Check the photo."
_NAMES_PHOTO = re.compile(r"\b(?:photo|picture|image)", re.IGNORECASE)
_UNSTORABLE = re.compile("[\x00\ud800-\udfff]")  # a NUL or half a character: the database refuses the whole page for one
# "row 4", "rows 4, 5 and 6", "rows 4-6". A number that goes on as a date (2/11/26) or a decimal (2.5 kg) names no row
_ROW_NUMBER = r"\d+(?!\d|[./]\d)"
_ROWS_NAMED = re.compile(rf"\brow\s+{_ROW_NUMBER}(?!-\d)|\brows\s+{_ROW_NUMBER}(?:(?:\s*,\s*|\s+and\s+|\s*&\s*|\s+to\s+|\s*-\s*){_ROW_NUMBER})*",
                         re.IGNORECASE)


def placeholderText(pageIndex: int) -> str:
    """The first cell of the row that stands in for an unread page; the user sees pages counted from 1."""
    return _PLACEHOLDER.format(n=pageIndex + 1)


def _cell(value) -> str:
    return "" if value is None else str(value).strip()


def pageRows(rawRows, width: int, modelMarks=()) -> tuple[list[list[str]], list[list[int]]]:
    """A page's rows as text, `width` cells each, plus its doubtful [row, col] cells, sorted and unique.

    A row with too many cells keeps the extra text in its last cell, and the whole row is doubtful.
    A short row is padded, and the padding is doubtful. Rows with no text are left out, so the model's
    `modelMarks`, which count the rows it sent, are moved onto the rows kept.
    """
    rows: list[list[str]] = []
    doubtful: list[list[int]] = []
    keptAs: dict[int, int] = {}
    for rawIndex, raw in enumerate(rawRows or []):
        if not isinstance(raw, list):
            continue
        row = [_cell(v) for v in raw]
        if not any(row):
            continue
        r = len(rows)
        keptAs[rawIndex] = r
        if len(row) > width:
            row = row[:width - 1] + [" ".join(v for v in row[width - 1:] if v)]
            doubtful.extend([r, c] for c in range(width))
        elif len(row) < width:
            doubtful.extend([r, c] for c in range(len(row), width))
            row = row + [""] * (width - len(row))
        rows.append(row)
    doubtful.extend([keptAs[r], c] for r, c in modelMarks if r in keptAs and 0 <= c < width)
    doubtful.extend([r, c] for r, row in enumerate(rows) for c, v in enumerate(row) if _DOTTED_THOUSANDS.fullmatch(v))
    return rows, sorted(map(list, {tuple(d) for d in doubtful}))


def _kind(value: str):
    v = value.strip()
    if v in _EMPTY_MARKERS or v.casefold() in _DITTO:
        return None
    return "number" if _number(v) is not None else "date" if _dayFirst(v) is not None else "text"


def _columnKinds(rows: list[list[str]]) -> list:
    """Per column, the kind (number, date, text) of at least 70% of its written values; None when mixed or empty."""
    kinds = []
    for c in range(max((len(r) for r in rows), default=0)):
        seen = [k for k in (_kind(r[c]) for r in rows if c < len(r)) if k]
        top = max(set(seen), key=seen.count) if seen else None
        kinds.append(top if top and seen.count(top) >= 0.7 * len(seen) else None)
    return kinds


def otherRegister(reference: list[list[str]], rows: list[list[str]]) -> bool:
    """True when at least half of the columns both pages fill hold another kind of value than on the page that gave
    the heading (names under Date, numbers under Item): a page of another register read against these columns."""
    pairs = [(a, b) for a, b in zip(_columnKinds(reference), _columnKinds(rows)) if a and b]
    differ = sum(a != b for a, b in pairs)
    return differ >= 2 and differ * 2 >= len(pairs)


def photoSharpness(photo: bytes) -> tuple[float, float]:
    """(weakest, ratio) for a page photo scaled to 1,000 px wide: the 99.5th percentile of the second difference across
    and down the page, the weaker of the two, and how many times stronger the other is. Ink strokes in focus give
    sharp steps both ways; a photo out of focus is weak both ways, one smeared by a moving hand weak one way only."""
    import fitz
    import numpy as np
    pix = fitz.Pixmap(fitz.csGRAY, fitz.Pixmap(photo))
    pix = fitz.Pixmap(pix, 1000, max(1, round(1000 * pix.height / pix.width)), None)
    a = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.stride)[:, :pix.width].astype(np.float32)
    across = np.percentile(np.abs(2 * a[1:-1, 1:-1] - a[1:-1, :-2] - a[1:-1, 2:]), 99.5)
    down = np.percentile(np.abs(2 * a[1:-1, 1:-1] - a[:-2, 1:-1] - a[2:, 1:-1]), 99.5)
    weakest = float(min(across, down))
    return weakest, float(max(across, down)) / max(weakest, 1.0)


def mostlyDoubtful(rows: list[list[str]], modelMarks) -> bool:
    """The model itself doubted more than half the page's cells: it guessed at a page it could not read.

    Only the model's own marks count; a row padded or cut to the register's width is marked by pageRows, not guessed.
    """
    marks = {tuple(m) for m in modelMarks or [] if len(m) == 2}
    return bool(rows) and len(marks) * 2 > sum(len(row) for row in rows)


@dataclass
class DraftOutcome:
    state: str                 # "ready" or "failed"
    draft: dict | None = None  # None with "ready" means nothing usable: the result route answers 422
    reason: str | None = None  # the user's sentence with "failed"


def buildDraft(columns: list[str], pages: list[dict]) -> DraftOutcome:
    """Merge read pages, in page order, into the draft the user reviews.

    Each page is {"index", "rows", "doubtful", "unread"}, its rows already `len(columns)` wide.
    An unread page becomes one highlighted placeholder row in its place. More than half the pages unread,
    or no real row at all, fails the batch.
    """
    pages = sorted(pages, key=lambda p: p["index"])
    unread = sum(1 for p in pages if p.get("unread"))
    realRows = sum(len(p.get("rows") or []) for p in pages if not p.get("unread"))
    if not pages or realRows == 0 or unread * 2 > len(pages):
        return DraftOutcome("failed", reason=MOSTLY_UNREAD)
    if not columns:
        return DraftOutcome("ready")
    width = len(columns)
    rows, provenance, marks = [], [], []
    for p in pages:
        if p.get("unread"):
            r = len(rows)
            rows.append([placeholderText(p["index"])] + [""] * (width - 1))
            provenance.append({"rowIndex": r, "pageIndex": p["index"]})
            marks.extend({"rowIndex": r, "colIndex": c} for c in range(width))
            continue
        start = len(rows)
        for row in p.get("rows") or []:
            provenance.append({"rowIndex": len(rows), "pageIndex": p["index"]})
            rows.append(row)
        marks.extend({"rowIndex": start + r, "colIndex": c} for r, c in p.get("doubtful") or [])
    return DraftOutcome("ready", draft={"columns": _uniqueNames(columns), "rows": rows, "provenance": provenance, "lowConfidenceCells": marks})


def _uniqueNames(columns: list[str]) -> list[str]:
    """Headings confirm accepts: a blank one becomes "Column 7", a repeated one "Amount 2" (a cash book's two sides)."""
    names, seen = [], set()
    for i, column in enumerate(columns):
        name = column.strip() or f"Column {i + 1}"
        base, n = name, 1
        while name.lower() in seen:
            n += 1
            name = f"{base} {n}"
        seen.add(name.lower())
        names.append(name)
    return names


# the automatic review of a read page
def _asStored(value: str):
    """A cell as confirm would store it, to compare what the photo shows with the table: 420/- is 420, 9/11/26 is 09/11/2026."""
    v = " ".join(value.split())
    if re.fullmatch(r"\d+( \d+)+", v):  # 98765 43211: a mobile number written with a space
        v = v.replace(" ", "")
    if v in _EMPTY_MARKERS:
        return ""
    number = _number(v)
    if number is not None and not _LEADING_ZERO.fullmatch(v):
        return round(number, 2)
    day = _dayFirst(v)
    return day.date().isoformat() if day is not None else v.casefold()


def _columnOf(columns: list[str], heading: str) -> int | None:
    """The column with this heading: exactly as it is first, because two can differ only in their spaces."""
    if heading in columns:
        return columns.index(heading)
    collapsed = [" ".join(c.split()) for c in columns]
    heading = " ".join(heading.split())
    return collapsed.index(heading) if heading in collapsed else None


def _claimsPhoto(finding: dict, cell: str) -> bool:
    """The reason says what the photo shows, and not only something the owner can check in the table. In a missing value or
    a misspelling a `seen` unlike the cell tells so; in the other kinds `seen` often holds a value of the table."""
    return (bool(_NAMES_PHOTO.search(finding["reason"]))
            or finding["problem"] in ("missing_value", "spelling") and finding["seen"].strip() not in ("", cell.strip()))


def _lostRows(rows: list[list[str]], photoRows) -> list[dict]:
    """A finding for each place where the photo has more rows than the table, on the row above the gap, or on the page's
    first row when the gap is above it. Rows are compared by their first two written values, so a misread one costs only its
    place: a gap needs one row more on the photo, not a row that differs."""
    def named(row) -> tuple:
        return tuple([_asStored(v) for v in row if isinstance(v, str) and v.strip()][:2])

    onPhoto = [name for row in (photoRows if isinstance(photoRows, list) else []) if isinstance(row, list) and (name := named(row))]
    steps = SequenceMatcher(None, [named(row) for row in rows], onPhoto, autojunk=False).get_opcodes()
    return [{"row": max(above, 1) - 1, "col": None, "problem": "missing_row", "seen": "",
             "reason": _LOST_ROW.format(f"below row {above}" if above else "above row 1")}
            for _, top, above, start, end in steps if end - start > above - top]


def pageFindings(columns: list[str], rows: list[list[str]], issues: list, photoRows=None) -> list[dict]:
    """What the model wants checked on one page, as {"row", "col", "problem", "seen", "reason"} counted within the page;
    `col` is None for a whole row. Left out: a row or heading that does not exist, a "misread" whose photo value is
    what the table says, a missing value where nothing is blank, and an item of the wrong shape, without a reason or with
    text the database refuses.
    A reason that says what the photo shows is replaced; `seen` keeps the value and never goes to the app.
    `photoRows` are the rows the model sees on the photo; those the table lacks are added as "missing_row"."""
    findings = []
    for issue in issues:
        fields = [issue.get(k) for k in ("row", "column", "problem", "seen", "reason")] if isinstance(issue, dict) else [None]
        if not all(isinstance(v, str) for v in fields):
            continue
        named, heading, problem, seen, reason = fields
        match = re.fullmatch(r"r(\d{1,4})", named.strip())
        row = int(match[1]) - 1 if match else -1
        col = _columnOf(columns, heading) if heading else None
        reason = " ".join(re.sub("[{}]", "", reason).split())[:_REASON_LENGTH]  # {row:N} is the server's own mark
        if not 0 <= row < len(rows) or (heading and col is None) or not reason or _UNSTORABLE.search(problem + seen + reason):
            continue
        if problem == "misread" and col is not None and seen.strip() and _asStored(seen) == _asStored(rows[row][col]):
            continue
        if problem == "missing_value" and (col is None or _asStored(rows[row][col]) != ""):
            continue  # nothing is blank there: the model means a row the table lacks, which _lostRows reports with its place
        findings.append({"row": row, "col": col, "problem": problem, "seen": seen, "reason": reason})
    misread = {(f["row"], f["col"]) for f in findings if f["problem"] == "misread"}
    for f in findings:
        # every reason of a misread cell: a second one speaks of the value on the photo too, not of the one in the table
        if (f["row"], f["col"]) in misread or _claimsPhoto(f, "" if f["col"] is None else rows[f["row"]][f["col"]]):
            f["reason"] = _LOOK.format("row" if f["col"] is None else "cell")
    return findings + _lostRows(rows, photoRows)


def reviewSecondsLeft(readyAt: str, now: datetime | None = None) -> float:
    """Seconds a review still has; `readyAt` is the ready batch's updated_at."""
    return REVIEW_WITHIN_SECONDS - ((now or datetime.now(timezone.utc)) - datetime.fromisoformat(readyAt)).total_seconds()


def reviewAnswer(pages: list[dict], provenance: list[dict], late: bool) -> dict | None:
    """The review the app gets, its findings moved to their rows in the whole table; None when no page has one.

    `pages` are {"page_index", "review"}. The model saw one page, so a row number in its reasons becomes {row:N} with
    N the row's index in the draft; the app shows the number that row has on screen. When it is `late`, a page still
    waiting counts as failed: its review was lost.
    """
    findings, notChecked, states = [], [], set()
    for page in pages:
        review = page["review"]
        if not review:
            continue
        index, state = page["page_index"], review["state"]
        if state == "waiting" and late:
            state = "failed"
        states.add(state)
        if state not in ("done", "waiting"):
            notChecked.append({"pageIndex": index, "why": state})
        if not review.get("findings"):
            continue
        onPage = [p["rowIndex"] for p in provenance if p["pageIndex"] == index]

        def named(match: re.Match) -> str:
            return re.sub(r"\d+", lambda n: f"{{row:{onPage[int(n[0]) - 1]}}}" if 1 <= int(n[0]) <= len(onPage) else n[0], match[0])

        findings.extend({"rowIndex": onPage[f["row"]], "colIndex": f["col"], "problem": f["problem"],
                         "reason": _ROWS_NAMED.sub(named, f["reason"])} for f in review["findings"])
    if not states:
        return None
    state = "running" if "waiting" in states else "incomplete" if "failed" in states else "done"
    return {"state": state, "findings": findings, "pagesNotChecked": notChecked}


class ConfirmRefused(ValueError):
    """A confirm payload the server cannot store; `message` is the sentence the user sees."""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


def validateConfirm(body) -> tuple[str, list[str], list[list[str]]]:
    """The confirm payload as (tableName, columns, rows), or ConfirmRefused. Cells and column names are kept as sent; the table name is trimmed."""
    if not isinstance(body, dict):
        raise ConfirmRefused("The table could not be saved because the request was not valid.")
    tableName, columns, rows = body.get("tableName"), body.get("columns"), body.get("rows")
    if not isinstance(tableName, str) or not tableName.strip():
        raise ConfirmRefused("Please give the table a name.")
    if not isinstance(columns, list) or not columns or len(columns) > MAX_COLUMNS:
        raise ConfirmRefused(f"The table needs between 1 and {MAX_COLUMNS} columns.")
    if not all(isinstance(c, str) and c.strip() for c in columns):
        raise ConfirmRefused("Every column needs a name.")
    if len({c.strip().lower() for c in columns}) != len(columns):
        raise ConfirmRefused("Two columns have the same name. Please rename one of them.")
    if not isinstance(rows, list) or not rows:
        raise ConfirmRefused("The table has no rows to save.")
    if len(rows) > MAX_ROWS:
        raise ConfirmRefused(f"A scanned table can have at most {MAX_ROWS} rows.")
    for row in rows:
        if not isinstance(row, list) or len(row) != len(columns) or not all(isinstance(v, str) for v in row):
            raise ConfirmRefused("Some rows do not match the table's columns. Please review the table and try again.")
    return tableName.strip(), columns, rows


def _isUneditedPlaceholder(row: list[str]) -> bool:
    return bool(re.fullmatch(_PLACEHOLDER.format(n=r"\d+").replace(".", r"\."), row[0])) and not any(row[1:])


def _number(value: str) -> float | None:
    match = _NUMBER.fullmatch(value.strip())
    if not match or not (match.group(2) or match.group(3)):
        return None
    number = float((match.group(2) or "0").replace(",", "")) + _FRACTION.get(match.group(3), 0.0)
    return -number if match.group(1) == "-" else number


def _dayFirst(value: str):
    """03/11/26 as 3 November 2026; None when it is not a d/m/y date (31/02/2026, 12/31/26)."""
    match = _DAY_FIRST.fullmatch(value.strip())
    if not match:
        return None
    day, month, year = (int(part) for part in match.groups())
    try:
        return pd.Timestamp(year + 2000 if year < 100 else year, month, day)
    except ValueError:
        return None


def _fillDittos(values: list) -> list:
    """A ditto mark means the value above it; with nothing written above, the mark is kept as written."""
    above = None
    filled = []
    for v in values:
        if v is not None and v.strip().casefold() in _DITTO and above is not None:
            v = above
        filled.append(v)
        if v is not None:
            above = v
    return filled


def confirmFrame(columns: list[str], rows: list[list[str]]) -> pd.DataFrame:
    """The confirmed table before the loaders' usual typing.

    Unedited placeholder rows are dropped. Empty markers ("", "—", "–", "-") become empty. A ditto mark
    (", "", '', ,, 〃 or ″) takes the value written above it. A column whose every remaining value is a number,
    written with thousands commas, a rupee sign or "Rs", a "/-" after it, or ½ ¼ ¾, becomes numbers: whole
    numbers (Int64) when every value is whole. A value written with leading zeros (007)
    keeps the column text. A column whose every value is a d/m/y date (03/11/2026, 3-11-26, 15.11.2026) becomes
    dates read day first, as Indian registers write them; one value that is no d/m/y date (31/02/2026, 12/31/26)
    keeps the column text. Any other column is text (string dtype) exactly as written, so the loaders' typing
    leaves it alone: it would turn 10:30 into today's date.
    """
    kept = [row for row in rows if not _isUneditedPlaceholder(row)]
    data = [[None if v.strip() in _EMPTY_MARKERS else v for v in row] for row in kept]
    frame = pd.DataFrame(data, columns=columns, dtype=object)
    for column in columns:
        frame[column] = _fillDittos(list(frame[column]))
        present = [v for v in frame[column] if v is not None]
        if present and all(_number(v) is not None for v in present) and not any(_LEADING_ZERO.fullmatch(v.strip()) for v in present):
            whole = all(_number(v).is_integer() for v in present)
            frame[column] = pd.Series([None if v is None else _number(v) for v in frame[column]], dtype="Int64" if whole else "float64")
        elif present and all(_dayFirst(v) is not None for v in present):
            frame[column] = pd.Series([None if v is None else _dayFirst(v) for v in frame[column]], dtype="datetime64[ns]")
        else:
            frame[column] = frame[column].astype("string")
    return frame
