"""Draft building from read pages, and the confirm payload's checks and table frame."""
import math
from datetime import datetime, timezone

import pytest

from api.services import scanDrafts
from api.services.scanDrafts import (ConfirmRefused, buildDraft, confirmFrame, pageFindings, pageRows, placeholderText,
                                     reviewAnswer, reviewSecondsLeft, validateConfirm)


def test_page_rows_turn_every_cell_into_text():
    rows, doubtful = pageRows([[1, None, 2.5, " a "]], 4)
    assert rows == [["1", "", "2.5", "a"]]
    assert doubtful == []


def test_a_long_row_keeps_its_extra_text_in_the_last_column_and_is_marked():
    rows, doubtful = pageRows([["a", "b", "c", "d"]], 2)
    assert rows == [["a", "b c d"]]
    assert doubtful == [[0, 0], [0, 1]]


def test_a_short_row_is_padded_and_the_padding_is_marked():
    rows, doubtful = pageRows([["a"]], 3)
    assert rows == [["a", "", ""]]
    assert doubtful == [[0, 1], [0, 2]]


def test_empty_rows_and_non_rows_are_left_out():
    rows, _ = pageRows([["", None], "junk", ["x", ""]], 2)
    assert rows == [["x", ""]]


def test_a_number_written_with_dots_for_thousands_is_marked_doubtful():
    # "1.000" may be one thousand written with a dot, or a comma that looks like one; stored, it would be 1
    rows, doubtful = pageRows([["Cash", "1.000"], ["x", "12.400"], ["y", "1.5"], ["z", "15.11.2026"],
                               ["a", "6.000/-"], ["b", "Rs. 1.25.000"], ["c", "1.5/-"], ["d", "0.500"]], 2)
    assert rows[0] == ["Cash", "1.000"]
    assert doubtful == [[0, 1], [1, 1], [4, 1], [5, 1]]


def test_a_page_with_more_than_half_its_cells_in_doubt_counts_as_mostly_doubtful():
    rows = [["a", "b"], ["c", "d"]]
    assert scanDrafts.mostlyDoubtful(rows, [[0, 0], [0, 1], [1, 0]])
    assert not scanDrafts.mostlyDoubtful(rows, [[0, 0], [0, 1]])
    assert not scanDrafts.mostlyDoubtful([], [])


def page(index, rows=(), doubtful=(), unread=False):
    return {"index": index, "rows": [list(r) for r in rows], "doubtful": [list(d) for d in doubtful], "unread": unread}


def test_the_draft_keeps_page_then_row_order_with_provenance_and_marks():
    outcome = buildDraft(["A", "B"], [
        page(2, [["c", "3"]]),
        page(0, [["a", "1"], ["b", "2"]], doubtful=[[1, 1]]),
    ])
    assert outcome.state == "ready"
    assert outcome.draft == {
        "columns": ["A", "B"],
        "rows": [["a", "1"], ["b", "2"], ["c", "3"]],
        "provenance": [{"rowIndex": 0, "pageIndex": 0}, {"rowIndex": 1, "pageIndex": 0}, {"rowIndex": 2, "pageIndex": 2}],
        "lowConfidenceCells": [{"rowIndex": 1, "colIndex": 1}],
    }


def test_an_unread_page_becomes_a_highlighted_placeholder_row_in_its_place():
    outcome = buildDraft(["A", "B"], [page(0, [["a", "1"]]), page(1, unread=True), page(2, [["c", "3"]])])
    draft = outcome.draft
    assert draft["rows"][1] == [placeholderText(1), ""]
    assert placeholderText(1) == "Page 2 could not be read. Rescan it or type its rows in."
    assert draft["provenance"][1] == {"rowIndex": 1, "pageIndex": 1}
    assert {"rowIndex": 1, "colIndex": 0} in draft["lowConfidenceCells"]
    assert {"rowIndex": 1, "colIndex": 1} in draft["lowConfidenceCells"]


def test_more_than_half_the_pages_unread_fails_the_batch():
    outcome = buildDraft(["A"], [page(0, [["a"]]), page(1, unread=True), page(2, unread=True)])
    assert outcome.state == "failed"
    assert outcome.reason == scanDrafts.MOSTLY_UNREAD


def test_exactly_half_unread_still_gives_a_draft():
    assert buildDraft(["A"], [page(0, [["a"]]), page(1, unread=True)]).state == "ready"


def test_no_real_rows_fails_the_batch():
    outcome = buildDraft(["A"], [page(0), page(1)])
    assert (outcome.state, outcome.reason) == ("failed", scanDrafts.MOSTLY_UNREAD)


def test_no_columns_gives_ready_with_no_draft():
    outcome = buildDraft([], [page(0, [["a"]])])
    assert (outcome.state, outcome.draft) == ("ready", None)


BODY = {"tableName": " Ledger Nov ", "columns": ["Date", "Credit"], "rows": [["2026-11-03", "250.00"]]}


def test_a_good_payload_is_accepted_as_sent():
    assert validateConfirm(BODY) == ("Ledger Nov", ["Date", "Credit"], [["2026-11-03", "250.00"]])


@pytest.mark.parametrize("change", [
    {"tableName": "  "}, {"tableName": 5}, {"columns": []}, {"columns": ["A", ""]}, {"columns": ["A", "a "]},
    {"columns": "A"}, {"rows": []}, {"rows": [["only one"]]}, {"rows": [["a", 1]]}, {"rows": ["ab"]},
    {"rows": [["a", "b"]] * (scanDrafts.MAX_ROWS + 1)},
])
def test_a_bad_payload_is_refused_with_a_sentence(change):
    with pytest.raises(ConfirmRefused) as refused:
        validateConfirm({**BODY, **change})
    assert refused.value.message.endswith(".")


def test_a_payload_that_is_not_an_object_is_refused():
    with pytest.raises(ConfirmRefused):
        validateConfirm(["not", "an", "object"])


def cells(frame, column):
    import pandas as pd
    return [None if v is None or (not isinstance(v, str) and pd.isna(v)) else v for v in frame[column].tolist()]


def test_dashes_and_blanks_become_empty_and_amounts_become_numbers():
    frame = confirmFrame(["Item", "Credit", "Debit"], [
        ["Item 7", "250.00", "—"],
        ["Item 8", "-", "1,25,000.50"],
        ["Item 9", "₹ 1,000", ""],
    ])
    assert cells(frame, "Item") == ["Item 7", "Item 8", "Item 9"]
    assert cells(frame, "Credit") == [250.0, None, 1000.0]
    assert cells(frame, "Debit") == [None, 125000.5, None]


def test_amounts_written_with_a_dash_suffix_or_rs_become_numbers():
    frame = confirmFrame(["Amount"], [["420/-"], ["Rs. 1,250/-"], ["rs 99"], ["150/="], ["INR 10"]])
    assert cells(frame, "Amount") == [420.0, 1250.0, 99.0, 150.0, 10.0]


def test_ditto_marks_copy_the_value_above_before_typing():
    import pandas as pd
    frame = confirmFrame(["Date", "Customer"], [
        ["01/12/26", "Ramesh"],
        ['"', '""'],
        ["〃", "Sunita"],
        ["-", ",,"],
        ['"', "Mohan"],
    ])
    assert cells(frame, "Date")[:3] == [pd.Timestamp("2026-12-01")] * 3
    assert pd.isna(cells(frame, "Date")[3])
    assert cells(frame, "Date")[4] == pd.Timestamp("2026-12-01")
    assert cells(frame, "Customer") == ["Ramesh", "Ramesh", "Sunita", "Sunita", "Mohan"]


def test_fractions_written_with_half_quarter_signs_become_numbers():
    frame = confirmFrame(["Qty"], [["1½"], ["¾"], ["2"], ["Rs 10¼/-"], ["-1½"]])
    assert cells(frame, "Qty") == [1.5, 0.75, 2.0, 10.25, -1.5]


def test_a_double_prime_is_read_as_a_ditto_mark():
    import pandas as pd
    frame = confirmFrame(["Date"], [["01/12/26"], ["\u2033"]])
    assert cells(frame, "Date") == [pd.Timestamp("2026-12-01")] * 2


def test_a_ditto_mark_with_nothing_above_stays_as_written():
    frame = confirmFrame(["Note"], [['"'], ["x"]])
    assert cells(frame, "Note") == ['"', "x"]


def test_a_column_with_any_text_keeps_every_value_as_written():
    frame = confirmFrame(["Remarks"], [["1,000"], ["carry fwd"]])
    assert cells(frame, "Remarks") == ["1,000", "carry fwd"]


def test_register_dates_are_read_day_first():
    import pandas as pd
    frame = confirmFrame(["Date", "Note"], [["03/11/2026", "03/11/2026 cash"], ["15.11.26", "x"], ["-", "y"]])
    assert cells(frame, "Date")[:2] == [pd.Timestamp("2026-11-03"), pd.Timestamp("2026-11-15")]
    assert pd.isna(cells(frame, "Date")[2])
    assert cells(frame, "Note")[0] == "03/11/2026 cash"


def test_a_date_a_month_first_reading_would_fix_keeps_the_column_text():
    frame = confirmFrame(["Date"], [["13/01/26"], ["12/31/26"], ["01/12/26"]])
    assert cells(frame, "Date") == ["13/01/26", "12/31/26", "01/12/26"]


def test_codes_written_with_leading_zeros_keep_their_zeros():
    frame = confirmFrame(["Code", "Qty"], [["007", "05"], ["012", "1"], ["120", "2"]])
    assert cells(frame, "Code") == ["007", "012", "120"]
    assert cells(frame, "Qty") == ["05", "1", "2"]


def test_whole_numbers_are_stored_as_integers_and_written_decimals_as_decimals():
    frame = confirmFrame(["Bill No", "Phone", "Rate", "Paid"], [["101", "9876543210", "12.50", "Rs. 1,250/-"],
                                                               ["102", "-", "8", "Rs. 99"], ["103", "8012345678", "100", "450.00"]])
    assert str(frame["Paid"].dtype) == "Int64" and cells(frame, "Paid") == [1250, 99, 450]
    assert str(frame["Bill No"].dtype) == "Int64" and cells(frame, "Bill No") == [101, 102, 103]
    assert str(frame["Phone"].dtype) == "Int64" and cells(frame, "Phone") == [9876543210, None, 8012345678]
    assert str(frame["Rate"].dtype) == "float64" and cells(frame, "Rate") == [12.5, 8.0, 100.0]


def test_text_columns_are_not_retyped_when_the_table_is_saved():
    from api.services.dataLoadService import dataLoadService
    frame = dataLoadService._sanitizeDfForParquet(confirmFrame(
        ["Time", "Code", "Day"], [["10:30", "007", "12/03"], ["14:05", "012", "15/03"], ["9:00", "-", "2/4"]]))
    assert cells(frame, "Time") == ["10:30", "14:05", "9:00"]
    assert cells(frame, "Code") == ["007", "012", None]
    assert cells(frame, "Day") == ["12/03", "15/03", "2/4"]


def test_do_written_under_a_value_is_a_ditto_mark():
    frame = confirmFrame(["Item"], [["Rice"], ["do."], ["Do"], ["-do-"], ["Dal"], ["DO."]])
    assert cells(frame, "Item") == ["Rice"] * 4 + ["Dal"] * 2


def test_a_date_column_with_an_impossible_date_stays_text():
    frame = confirmFrame(["Date"], [["31/02/2026"], ["01/03/2026"]])
    assert cells(frame, "Date") == ["31/02/2026", "01/03/2026"]


def test_an_unedited_placeholder_row_is_dropped_and_an_edited_one_kept():
    frame = confirmFrame(["A", "B"], [
        [placeholderText(4), ""],
        [placeholderText(5), "typed in"],
        ["x", "1"],
    ])
    assert cells(frame, "A") == [placeholderText(5), "x"]


def test_the_models_doubtful_cells_follow_their_rows_past_dropped_blank_rows():
    rows, doubtful = pageRows([["a", "1"], ["", ""], ["b", "2"]], 2, [[2, 1], [1, 0], [-1, 0], [0, 5]])
    assert rows == [["a", "1"], ["b", "2"]]
    assert doubtful == [[1, 1]]


def test_doubtful_cells_are_listed_once_in_order():
    _, doubtful = pageRows([["a"]], 2, [[0, 1], [0, 0]])
    assert doubtful == [[0, 0], [0, 1]]


def test_the_draft_gives_repeated_and_blank_headings_names_confirm_accepts():
    pages = [{"index": 0, "rows": [["1/12/26", "Sales", "3698", "1/12/26", "Rent", "100", "x"]], "doubtful": []}]
    draft = buildDraft(["Date", "Receipts", "Amount", "date", "Payments", "Amount", " "], pages).draft
    assert draft["columns"] == ["Date", "Receipts", "Amount", "date 2", "Payments", "Amount 2", "Column 7"]
    validateConfirm({"tableName": "Cash book", "columns": draft["columns"], "rows": draft["rows"]})


def _page(blur=None):
    import fitz
    import numpy as np
    doc = fitz.open()
    page = doc.new_page(width=420, height=595)
    for i in range(18):
        page.insert_text((30, 40 + i * 30), f"{i + 1}/12/26   Ramesh   Atta 10kg   2   420   840", fontsize=13)
    pix = page.get_pixmap(dpi=250, colorspace=fitz.csGRAY)
    a = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.stride)[:, :pix.width].astype(np.float32)
    if blur == "defocus":  # three box passes each way: close to a lens out of focus
        for axis in (0, 1, 0, 1, 0, 1):
            a = sum(np.roll(a, k, axis=axis) for k in range(-4, 5)) / 9
    if blur == "smear":
        a = sum(np.roll(a, k, axis=1) for k in range(-12, 13)) / 25
    out = np.ascontiguousarray(a.clip(0, 255).astype(np.uint8))
    return fitz.Pixmap(fitz.csGRAY, out.shape[1], out.shape[0], out.tobytes(), False).tobytes("jpeg")


def test_sharpness_tells_a_page_in_focus_from_one_out_of_focus_or_smeared():
    from api.services.scanDrafts import photoSharpness
    sharp, defocused, smeared = (photoSharpness(_page(b)) for b in (None, "defocus", "smear"))
    assert sharp[0] >= 8 and sharp[1] <= 3
    assert defocused[0] < 8
    assert smeared[1] > 3


# the automatic review: which findings are kept, and where they point in the whole table
COLS, ROWS = ["Item", "Qty", "Amount"], [["Tea", "7", "420/-"], ["Rice", "2", "80"]]


def issue(**k):
    return {"row": "r1", "column": "Qty", "problem": "misread", "seen": "2", "reason": "Photo shows 2, not 7", **k}


def test_a_finding_names_the_cell_by_its_place_on_the_page():
    assert pageFindings(COLS, ROWS, [issue()]) == [{"row": 0, "col": 1, "problem": "misread", "seen": "2", "reason": "Check this cell against the photo."}]


@pytest.mark.parametrize("claim", [
    issue(seen="", reason="Written as 2 in row 1"), issue(problem="does_not_add_up", seen="", reason="The Photo has 420"),
    issue(row="r3", problem="missing_value", seen="5", reason="Qty in row 3 is 5"), issue(row="r3", problem="missing_value", seen="", reason="photo shows 5"),
    issue(column="Item", problem="spelling", seen="Team", reason="Item in row 1 is spelled Team"), issue(column="Item", problem="spelling", seen="tea", reason="written with a small t")])
def test_a_reason_that_says_what_the_photo_shows_is_replaced_and_the_value_stays_on_the_server(claim):
    found = pageFindings(COLS, [*ROWS, ["Salt", "", "20"]], [claim])[0]
    assert (found["reason"], found["seen"]) == ("Check this cell against the photo.", claim["seen"])


def test_every_reason_of_a_cell_the_model_calls_misread_is_replaced():
    """Its other reason speaks of the value on the photo too: "7 x 60 is 420, not 450" while the table says 420."""
    found = pageFindings(COLS, ROWS, [issue(column="Amount", problem="does_not_add_up", seen="", reason="7 x 60 is 420, not 450"), issue(column="Amount", seen="450"), issue(problem="does_not_add_up", seen="", reason="stays")])
    assert [f["reason"] for f in found] == ["Check this cell against the photo."] * 2 + ["stays"]


def test_a_whole_row_is_compared_with_the_photo_as_a_row():
    assert pageFindings(COLS, ROWS, [issue(column="", problem="repeated_row", seen="", reason="Row 1 is not in the photo")])[0]["reason"] == "Check this row against the photo."


@pytest.mark.parametrize("problem,seen,reason", [
    ("does_not_add_up", "420", "7 x 50 is 350, not 420"), ("impossible_value", "", "Month 13 does not exist"), ("repeated_row", "", "Row 2 repeats row 1"),
    ("wrong_column", "Tea", "Tea is written under Qty"), ("missing_value", "", "Qty is blank; 20 / 5 is 4"), ("spelling", "7", "7 is misspelled, likely Seven")])
def test_a_reason_that_can_be_checked_in_the_table_stays(problem, seen, reason):
    row = "r3" if problem == "missing_value" else "r1"
    assert pageFindings(COLS, [*ROWS, ["Salt", "", "20"]], [issue(row=row, problem=problem, seen=seen, reason=reason)])[0]["reason"] == reason


def test_a_finding_without_a_column_means_the_whole_row():
    assert pageFindings(COLS, ROWS, [issue(row="r2", column="", problem="repeated_row", seen="")])[0]["col"] is None


@pytest.mark.parametrize("bad", [
    issue(row="r3"), issue(row="r0", seen="5"), issue(row="2"), issue(column="Rate"),
    issue(row="r" + "9" * 5000), issue(seen="2\x00"), issue(problem="\x00"), issue(reason="2\x00, not 7"), issue(reason="\ud800"),   # Python or the database refuses these
    issue(column="Amount", seen="Rs. 420"),            # the photo says what the table says
    issue(reason="  "), issue(reason="{}"), {"row": "r1"}, "text", issue(seen=None)])
def test_a_finding_that_cannot_be_used_is_dropped(bad):
    assert pageFindings(COLS, ROWS, [bad, issue()]) == pageFindings(COLS, ROWS, [issue()])


@pytest.mark.parametrize("cell,seen,same", [
    ("98765 43211", "9876543211", True), ("-", "—", True), ("9/11/26", "09/11/2026", True), ("Tea", "TEA", True),
    ("007", "007", True), ("007", "7", False)])
def test_a_misread_is_dropped_when_the_photo_value_would_be_stored_the_same(cell, seen, same):
    assert (pageFindings(COLS, [["Tea", cell, "80"]], [issue(seen=seen)]) == []) is same


def test_only_a_misread_is_dropped_for_an_equal_value():
    assert len(pageFindings(COLS, ROWS, [issue(problem="does_not_add_up", seen="7")])) == 1


SALES = [["10/12/26", "Asha", "Tea", "40"], ["10/12/26", "Ravi", "Salt", "22"], ["11/12/26", '"', "Soap", "30"], ["12/12/26", "Asha", "Rice", "80"]]
ON_PHOTO = [["10/12/26", "Asha"], ["10/12/26", "Ravi"], ["11/12/26", '"'], ["12/12/26", "Asha"]]


@pytest.mark.parametrize("lost,places", [
    ([1], ["below row 1"]), ([3], ["below row 3"]), ([0], ["above row 1"]), ([0, 1], ["above row 1"]), ([1, 2], ["below row 1"]), ([1, 3], ["below row 1", "below row 2"])])
def test_a_row_of_the_photo_that_is_not_in_the_table_is_pointed_at_by_its_neighbour(lost, places):
    table = [row for r, row in enumerate(SALES) if r not in lost]
    found = pageFindings(["Date", "Name", "Item", "Amount"], table, [], ON_PHOTO)
    assert [f["reason"] for f in found] == [f"One or more rows may be missing {place}. Check the photo." for place in places]
    assert [f["row"] for f in found] == [int(place[-1]) - 1 for place in places]
    assert all((f["col"], f["problem"], f["seen"]) == (None, "missing_row", "") for f in found)


@pytest.mark.parametrize("table,photo", [
    (SALES, ON_PHOTO),
    ([SALES[0], ["10/12/26", "Rani", "Salt", "22"], *SALES[2:]], ON_PHOTO),   # a misread name is not a lost row
    ([SALES[0], *SALES], ON_PHOTO), (SALES, ON_PHOTO[:2]), (SALES, []), (SALES, None), (SALES, ["Asha", [], [None, 5], ["", " "], *ON_PHOTO])])
def test_a_table_with_every_row_of_the_photo_gets_no_missing_row(table, photo):
    assert pageFindings(["Date", "Name", "Item", "Amount"], table, [], photo) == []


@pytest.mark.parametrize("column", ["", "Item"])
def test_a_missing_value_where_nothing_is_blank_is_left_out(column):
    """The model's other name for a lost row, often with what it says; photoRows shows the row and its place."""
    lost = issue(column=column, problem="missing_value", seen="Salt", reason="Row for Salt is missing")
    assert [f["problem"] for f in pageFindings(COLS, ROWS, [lost], [["Salt", "1"], ["Tea", "7"], ["Rice", "2"]])] == ["missing_row"]


def test_a_value_written_another_way_is_still_the_same_row():
    table = [SALES[0], *SALES[2:]]
    found = pageFindings(["Date", "Name", "Item", "Amount"], table, [], [*ON_PHOTO[:2], ["11-12-2026", '"'], ["12-12-2026", "ASHA"]])
    assert [f["row"] for f in found] == [0]


def test_one_of_two_equal_rows_that_is_lost_is_noticed():
    assert [f["row"] for f in pageFindings(COLS, ROWS, [], [["Tea", "7"], ["Tea", "7"], ["Rice", "2"]])] == [0]


def test_a_lost_first_row_of_a_later_page_names_that_page_s_first_row():
    found = pageFindings(COLS, ROWS, [], [["Salt", "1"], ["Tea", "7"], ["Rice", "2"]])
    answer = reviewAnswer([{"page_index": 2, "review": done(*found)}], PLACES, late=False)
    assert answer["findings"] == [{"rowIndex": 4, "colIndex": None, "problem": "missing_row", "reason": "One or more rows may be missing above row {row:4}. Check the photo."}]


def test_braces_in_a_reason_are_left_out_because_the_server_marks_rows_with_them():
    assert pageFindings(COLS, ROWS, [issue(problem="does_not_add_up", reason="{row:5} is {2}")])[0]["reason"] == "row:5 is 2"


def test_a_reason_is_one_line_of_at_most_160_characters():
    assert pageFindings(COLS, ROWS, [issue(problem="does_not_add_up", reason="a\n" + "b" * 300)])[0]["reason"] == ("a " + "b" * 300)[:160]


def test_a_heading_with_a_line_break_is_still_found():
    assert pageFindings(["Item\nname", "Qty", "Amount"], ROWS, [issue(column="Item name", seen="")])[0]["col"] == 0


@pytest.mark.parametrize("heading,col", [("Item name", 0), ("Item  name", 1)])
def test_headings_that_differ_only_in_spaces_are_told_apart(heading, col):
    assert pageFindings(["Item name", "Item  name", "Amount"], ROWS, [issue(column=heading, seen="")])[0]["col"] == col


PLACES = [{"rowIndex": r, "pageIndex": p} for r, p in enumerate([0, 0, 0, 1, 2, 2])]


def done(*f):
    return {"state": "done", "findings": list(f)}


REPEATED = {"row": 1, "col": None, "problem": "repeated_row", "seen": "", "reason": "Row 2 repeats row 1 exactly"}


def test_findings_and_the_rows_they_name_are_moved_to_their_place_in_the_table():
    answer = reviewAnswer([{"page_index": 0, "review": done()}, {"page_index": 1, "review": {"state": "blurred"}},
                           {"page_index": 2, "review": done(REPEATED)}], PLACES, late=False)
    assert answer == {"state": "done",
        "findings": [{"rowIndex": 5, "colIndex": None, "problem": "repeated_row", "reason": "Row {row:5} repeats row {row:4} exactly"}],
        "pagesNotChecked": [{"pageIndex": 1, "why": "blurred"}]}


@pytest.mark.parametrize("text,shown", [
    ("Row 225 for Anil is missing after row 2", "Row 225 for Anil is missing after row {row:5}"),   # 225 is a bill
    ("Rows 1 and 2 are the same", "Rows {row:4} and {row:5} are the same"),
    ("Rows 1 to 2 are the same", "Rows {row:4} to {row:5} are the same"), ("Rows 1-2 are the same", "Rows {row:4}-{row:5} are the same"),
    ("Photo has row 2/11/26 Ramesh after row 1", "Photo has row 2/11/26 Ramesh after row {row:4}"),   # a date
    ("Row 2.5 kg is missing", "Row 2.5 kg is missing"), ("Row 2. Check it", "Row {row:5}. Check it"),
    ("In row 2, 1 x 47 is 47", "In row {row:5}, 1 x 47 is 47"),   # only "rows" takes a list
    ("3 x 40 is 120, not 150", "3 x 40 is 120, not 150")])
def test_only_numbers_of_rows_on_that_page_are_replaced(text, shown):
    assert reviewAnswer([{"page_index": 2, "review": done({**REPEATED, "reason": text})}], PLACES, False)["findings"][0]["reason"] == shown


@pytest.mark.parametrize("states,late,state", [
    (["done", "waiting"], False, "running"), (["done", "waiting"], True, "incomplete"),
    (["failed", "waiting"], False, "running"), (["done", "failed"], False, "incomplete"),
    (["blurred", "other_register"], False, "done")])
def test_the_state_of_the_whole_review(states, late, state):
    assert reviewAnswer([{"page_index": i, "review": {"state": s}} for i, s in enumerate(states)], PLACES, late)["state"] == state


def test_a_page_that_never_finished_is_listed_as_failed_only_when_late():
    page = [{"page_index": 0, "review": {"state": "waiting"}}]
    assert reviewAnswer(page, PLACES, False)["pagesNotChecked"] == []
    assert reviewAnswer(page, PLACES, True)["pagesNotChecked"] == [{"pageIndex": 0, "why": "failed"}]


def test_no_review_at_all_gives_nothing():
    assert reviewAnswer([{"page_index": 0, "review": None}], PLACES, True) is None


def test_the_time_left_counts_from_the_moment_the_batch_was_ready():
    at = datetime(2027, 1, 1, 10, 0, tzinfo=timezone.utc)
    assert reviewSecondsLeft("2027-01-01T09:59:00Z", at) == 240
    assert reviewSecondsLeft("2027-01-01T09:50:00+00:00", at) < 0
