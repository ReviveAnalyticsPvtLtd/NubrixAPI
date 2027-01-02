"""Reading a batch, the watchdog, retention and KPIs after a confirm (handoff rev 2, §3.3, §5, §6)."""
import asyncio
import base64
import configparser
import copy
from datetime import timedelta
import re
import time
from unittest.mock import Mock

import pytest
from celery.exceptions import Retry
from loguru import logger

from api.services import scanDrafts
from api.services.scanDrafts import MOSTLY_UNREAD, buildDraft, placeholderText
from nubrix.components.handwrittenTableExtractor import PageUnreadable, ReadingServiceDown
from nubrix.triggers.tasks import scanBatchTask
from test.scanFakes import FakeStore, now


class FakeExtractor:
    """Answers each page from `answers`, keyed by the page index in its photo; records the columns it was given."""

    settings = {"maxConcurrency": 2}

    def __init__(self, answers):
        self.answers = answers
        self.calls = []

    @staticmethod
    def _index(b64Image):
        return int(base64.b64decode(b64Image).decode().split("-")[1])

    async def reviewPage(self, b64Image, columns, rows):
        """The page's answer: issues (none by default), a whole answer, an exception, or a function to await for either."""
        index = self._index(b64Image)
        self.calls.append((index, columns, rows))
        answer = self.answers.get(index, [])
        if callable(answer):
            answer = await answer()
        if isinstance(answer, Exception):
            raise answer
        return answer if isinstance(answer, dict) else {"photoRows": [], "issues": answer}

    async def readPage(self, b64Image, columns=None):
        index = self._index(b64Image)
        self.calls.append((index, columns))
        answer = self.answers[index]
        if isinstance(answer, Exception):
            raise answer
        return {"headers": answer.get("headers", []), "rows": answer.get("rows", []), "doubtful": answer.get("doubtful", [])}


def batchWith(store, count, state="queued"):
    batchId = store.add(state=state)
    for index in range(count):
        store.addPage(batchId, index, photo=f"page-{index}".encode())
    return batchId


class FakeTask:
    def __init__(self, retries=0):
        self.request = type("R", (), {"retries": retries})()
        self.retry = Mock(side_effect=Retry())
        self.app = Mock()


def test_the_first_page_gives_the_columns_the_others_are_read_against():
    store = FakeStore()
    batchId = batchWith(store, 3)
    extractor = FakeExtractor({
        0: {"headers": ["Date", "Amount"], "rows": [["1/11", "10"]]},
        1: {"rows": [["2/11", "20"], ["3/11"]], "doubtful": [[0, 1]]},
        2: {"rows": [["4/11", "40", "extra"]]},
    })
    scanBatchTask.processBatch(FakeTask(), batchId, store, extractor)
    row = store.batches[batchId]
    assert row["state"] == "ready"
    draft = row["draft"]
    assert draft["columns"] == ["Date", "Amount"]
    assert draft["rows"] == [["1/11", "10"], ["2/11", "20"], ["3/11", ""], ["4/11", "40 extra"]]
    assert [p["pageIndex"] for p in draft["provenance"]] == [0, 1, 1, 2]
    assert {"rowIndex": 1, "colIndex": 1} in draft["lowConfidenceCells"]
    assert {"rowIndex": 2, "colIndex": 1} in draft["lowConfidenceCells"]
    assert {"rowIndex": 3, "colIndex": 0} in draft["lowConfidenceCells"]
    assert sorted(extractor.calls) == [(0, None), (1, ["Date", "Amount"]), (2, ["Date", "Amount"])]


def test_an_unreadable_page_becomes_a_placeholder_row():
    store = FakeStore()
    batchId = batchWith(store, 3)
    extractor = FakeExtractor({0: {"headers": ["A"], "rows": [["a"]]}, 1: PageUnreadable(), 2: {"rows": [["c"]]}})
    scanBatchTask.processBatch(FakeTask(), batchId, store, extractor)
    draft = store.batches[batchId]["draft"]
    assert draft["rows"] == [["a"], [placeholderText(1)], ["c"]]
    assert store.pagesOf[batchId][1]["unread"] is True


def test_an_unreadable_first_page_hands_the_heading_to_the_next():
    store = FakeStore()
    batchId = batchWith(store, 3)
    extractor = FakeExtractor({0: PageUnreadable(), 1: {"headers": ["A"], "rows": [["b"]]}, 2: {"rows": [["c"]]}})
    scanBatchTask.processBatch(FakeTask(), batchId, store, extractor)
    assert store.batches[batchId]["draft"]["rows"] == [[placeholderText(0)], ["b"], ["c"]]


def test_a_page_read_mostly_in_doubt_is_shown_as_unread():
    # a blurred page comes back as guesses with most cells marked; one "rescan page 2" row helps more than a page of them
    store = FakeStore()
    batchId = batchWith(store, 3)
    extractor = FakeExtractor({
        0: {"headers": ["A", "B"], "rows": [["a", "b"]]},
        1: {"rows": [["c", "d"], ["e", "f"]], "doubtful": [[0, 0], [0, 1], [1, 1]]},
        2: {"rows": [["g", "h"]], "doubtful": [[0, 1]]},
    })
    scanBatchTask.processBatch(FakeTask(), batchId, store, extractor)
    draft = store.batches[batchId]["draft"]
    assert draft["rows"] == [["a", "b"], [placeholderText(1), ""], ["g", "h"]]
    assert store.pagesOf[batchId][1]["unread"] is True
    assert store.pagesOf[batchId][2]["unread"] is False


def test_a_first_page_read_mostly_in_doubt_hands_the_heading_to_the_next():
    store = FakeStore()
    batchId = batchWith(store, 2)
    extractor = FakeExtractor({
        0: {"headers": ["A", "B"], "rows": [["?", "?"]], "doubtful": [[0, 0], [0, 1]]},
        1: {"headers": ["A", "B"], "rows": [["c", "d"]]},
    })
    scanBatchTask.processBatch(FakeTask(), batchId, store, extractor)
    assert store.batches[batchId]["draft"]["rows"] == [[placeholderText(0), ""], ["c", "d"]]


def test_a_later_page_with_no_rows_is_shown_as_unread():
    store = FakeStore()
    batchId = batchWith(store, 3)
    extractor = FakeExtractor({0: {"headers": ["Date", "Amount"], "rows": [["1/11", "10"]]}, 1: {"rows": []}, 2: {"rows": [["2/11", "20"]]}})
    scanBatchTask.processBatch(FakeTask(), batchId, store, extractor)
    draft = store.batches[batchId]["draft"]
    assert draft["rows"] == [["1/11", "10"], [placeholderText(1), ""], ["2/11", "20"]]


SALES = {"headers": ["Date", "Customer", "Qty", "Amount"],
         "rows": [["1/12/26", "Ramesh", "2", "420"], ["2/12/26", "Sunita", "1", "145"], ["2/12/26", "Anil", "3", "66"]]}
WAGES = [["Zoya", "28", "450", "12600"], ["Mohan", "21", "-", "8400"], ["Arjun", "21", "450", "9450"]]


def test_a_page_whose_columns_hold_other_kinds_of_values_is_highlighted_whole():
    store = FakeStore()
    batchId = batchWith(store, 2)
    scanBatchTask.processBatch(FakeTask(), batchId, store, FakeExtractor({0: SALES, 1: {"rows": WAGES}}))
    draft = store.batches[batchId]["draft"]
    marked = {(c["rowIndex"], c["colIndex"]) for c in draft["lowConfidenceCells"]}
    assert marked == {(r, c) for r in (3, 4, 5) for c in range(4)}


def test_a_page_of_the_same_register_with_dittos_and_blanks_is_not_highlighted():
    store = FakeStore()
    batchId = batchWith(store, 2)
    more = {"rows": [['"', "Mohan", "1", "Rs. 1,250/-"], ["3/12/26", '"', "", "99"], ["", "Gopal", "2", ""]]}
    scanBatchTask.processBatch(FakeTask(), batchId, store, FakeExtractor({0: SALES, 1: more}))
    assert store.batches[batchId]["draft"]["lowConfidenceCells"] == []


def test_a_blurred_photo_has_every_cell_highlighted(monkeypatch):
    store = FakeStore()
    batchId = batchWith(store, 3)
    smeared = {"rows": [["4/12/26", "Gopal", "1", "90"]]}
    monkeypatch.setattr(scanDrafts, "photoSharpness", lambda photo: {b"page-1": (5.0, 1.0), b"page-2": (12.0, 6.0)}.get(photo, (40.0, 1.2)))
    scanBatchTask.processBatch(FakeTask(), batchId, store, FakeExtractor({0: SALES, 1: {"rows": SALES["rows"][:2]}, 2: smeared}))
    marked = {(c["rowIndex"], c["colIndex"]) for c in store.batches[batchId]["draft"]["lowConfidenceCells"]}
    assert marked == {(r, c) for r in (3, 4, 5) for c in range(4)}


def test_a_photo_the_sharpness_check_cannot_measure_is_read_as_usual():
    store = FakeStore()
    batchId = batchWith(store, 2)  # the fake photos are not images
    scanBatchTask.processBatch(FakeTask(), batchId, store, FakeExtractor({0: SALES, 1: {"rows": SALES["rows"][:1]}}))
    assert store.batches[batchId]["draft"]["lowConfidenceCells"] == []


def test_mostly_unreadable_pages_fail_the_batch_with_a_reason():
    store = FakeStore()
    batchId = batchWith(store, 3)
    extractor = FakeExtractor({0: {"headers": ["A"], "rows": [["a"]]}, 1: PageUnreadable(), 2: PageUnreadable()})
    scanBatchTask.processBatch(FakeTask(), batchId, store, extractor)
    assert (store.batches[batchId]["state"], store.batches[batchId]["fail_reason"]) == ("failed", MOSTLY_UNREAD)


def test_no_heading_on_any_page_leaves_no_draft():
    store = FakeStore()
    batchId = batchWith(store, 2)
    extractor = FakeExtractor({0: {"headers": [], "rows": [["x"]]}, 1: {"headers": [], "rows": [["y"]]}})
    scanBatchTask.processBatch(FakeTask(), batchId, store, extractor)
    assert store.batches[batchId]["state"] in ("ready", "failed")
    assert store.batches[batchId]["draft"] is None


def test_a_restarted_batch_skips_pages_already_read_and_reuses_the_heading():
    store = FakeStore()
    batchId = batchWith(store, 2)  # queued again by the watchdog after its reader died
    store.savePage(batchId, 0, {"headers": ["A"], "rows": [["a"]], "doubtful": []}, False)
    extractor = FakeExtractor({1: {"rows": [["b"]]}})
    scanBatchTask.processBatch(FakeTask(), batchId, store, extractor)
    assert extractor.calls == [(1, ["A"])]
    assert store.batches[batchId]["draft"]["rows"] == [["a"], ["b"]]


def test_an_unreachable_model_retries_the_batch_then_fails_it():
    store = FakeStore()
    batchId = batchWith(store, 2)
    extractor = FakeExtractor({0: {"headers": ["A"], "rows": [["a"]]}, 1: ReadingServiceDown()})
    with pytest.raises(Retry):
        scanBatchTask.processBatch(FakeTask(retries=0), batchId, store, extractor)
    assert store.batches[batchId]["state"] == "queued"  # so the retry's delivery can claim it
    scanBatchTask.processBatch(FakeTask(retries=3), batchId, store, extractor)
    assert (store.batches[batchId]["state"], store.batches[batchId]["fail_reason"]) == ("failed", scanBatchTask.SERVICE_DOWN)


def test_a_batch_discarded_while_it_is_read_ends_quietly():
    store = FakeStore()
    batchId = batchWith(store, 2)

    class Discarding(FakeExtractor):
        async def readPage(self, b64Image, columns=None):
            store.delete(batchId)
            store.photos.clear()
            return {"headers": ["A"], "rows": [["a"]], "doubtful": []}

    scanBatchTask.processBatch(FakeTask(), batchId, store, Discarding({}))
    assert batchId not in store.batches


# "processing": another delivery claimed it, so a resent or redelivered message reads nothing twice
@pytest.mark.parametrize("state", ["open", "processing", "ready", "failed", "confirmed"])
def test_a_batch_not_waiting_to_be_read_is_left_alone(state):
    store = FakeStore()
    batchId = batchWith(store, 1, state=state)
    extractor = FakeExtractor({})
    scanBatchTask.processBatch(FakeTask(), batchId, store, extractor)
    assert extractor.calls == [] and store.batches[batchId]["state"] == state


def stale(store, state, attempts=0, **values):
    return store.add(state=state, attempts=attempts, last_progress_at=(now() - timedelta(minutes=20)).isoformat(), **values)


def test_the_watchdog_queues_dead_readers_again_resends_waiting_batches_and_gives_up_after_three(monkeypatch):
    store = FakeStore()
    sent = Mock()
    monkeypatch.setattr(scanBatchTask, "sendProcess", sent)
    restart = stale(store, "processing", attempts=1)
    waiting = stale(store, "queued", attempts=3)  # never claimed: waiting never counts as a try
    giveUp = stale(store, "processing", attempts=3)
    fresh = store.add(state="processing")
    assert scanBatchTask.watch("app", store) == {"restarted": 1, "resent": 1, "failed": 1, "settled": 0}
    assert sorted(c.args[1] for c in sent.call_args_list) == sorted([restart, waiting])
    assert (store.batches[restart]["state"], store.batches[restart]["attempts"]) == ("queued", 2)
    assert (store.batches[waiting]["state"], store.batches[waiting]["attempts"]) == ("queued", 3)
    assert (store.batches[giveUp]["state"], store.batches[giveUp]["fail_reason"]) == ("failed", scanBatchTask.STUCK)
    assert store.batches[fresh]["state"] == "processing"


def test_a_reader_that_stopped_recording_progress_three_minutes_ago_counts_as_dead(monkeypatch):
    store = FakeStore()
    monkeypatch.setattr(scanBatchTask, "sendProcess", Mock())
    dead = store.add(state="processing", attempts=1, last_progress_at=(now() - timedelta(minutes=4)).isoformat())
    alive = store.add(state="processing", attempts=1, last_progress_at=(now() - timedelta(minutes=1)).isoformat())
    assert scanBatchTask.watch("app", store)["restarted"] == 1
    assert (store.batches[dead]["state"], store.batches[alive]["state"]) == ("queued", "processing")


def test_the_watchdog_offers_the_draft_again_after_a_confirm_that_crashed_before_saving():
    store = FakeStore()
    batchId = stale(store, "confirming", confirmed_table_name="sales")
    assert scanBatchTask.watch("app", store)["settled"] == 1
    assert (store.batches[batchId]["state"], store.batches[batchId]["confirmed_table_name"]) == ("ready", None)


def test_the_watchdog_marks_a_confirm_whose_table_was_saved_as_confirmed():
    store = FakeStore()
    batchId = stale(store, "confirming", confirmed_table_name="sales", draft={"columns": ["A"]})
    store.savedTables.add(("p1", "sales"))
    assert scanBatchTask.watch("app", store)["settled"] == 1
    assert (store.batches[batchId]["state"], store.batches[batchId]["draft"]) == ("confirmed", None)


def test_a_confirm_still_running_is_left_alone():
    store = FakeStore()
    batchId = store.add(state="confirming", last_progress_at=(now() - timedelta(minutes=5)).isoformat())
    assert scanBatchTask.watch("app", store)["settled"] == 0
    assert store.batches[batchId]["state"] == "confirming"


def test_two_deliveries_of_one_batch_read_it_once():
    store = FakeStore()
    batchId = batchWith(store, 1)
    extractor = FakeExtractor({0: {"headers": ["A"], "rows": [["a"]]}})
    scanBatchTask.processBatch(FakeTask(), batchId, store, extractor)
    scanBatchTask.processBatch(FakeTask(), batchId, store, extractor)
    assert extractor.calls == [(0, None)]


def test_progress_is_recorded_while_one_slow_page_is_read_and_stops_after(monkeypatch):
    class Slow(FakeExtractor):
        async def readPage(self, b64Image, columns=None):
            await asyncio.sleep(0.3)  # a dense page: minutes in real life, longer than the watchdog waits
            return await super().readPage(b64Image, columns)

    store = FakeStore()
    store.touch = Mock(side_effect=[RuntimeError("database hiccup")] + [None] * 100)  # a missed beat does not stop the read
    batchId = batchWith(store, 1)
    scanBatchTask.processBatch(FakeTask(), batchId, store, FakeExtractor({0: {"headers": ["A"], "rows": [["a"]]}}))
    store.touch.assert_not_called()  # a quick page: the claim's own time is fresh enough
    monkeypatch.setattr(scanBatchTask, "_PROGRESS_EVERY", timedelta(seconds=0.05))
    batchId = batchWith(store, 1)
    scanBatchTask.processBatch(FakeTask(), batchId, store, Slow({0: {"headers": ["A"], "rows": [["a"]]}}))
    assert store.get(batchId)["state"] == "ready"
    beats = store.touch.call_count
    assert beats >= 3  # recorded during the one page, the failed beat included
    time.sleep(0.2)
    assert store.touch.call_count == beats  # and not after the read ended


def test_maintenance_removes_old_batches_and_their_photos():
    store = FakeStore()
    old = store.add(state="confirmed", created_at=(now() - timedelta(days=31)).isoformat())
    store.addPage(old, 0)
    kept = store.add(state="ready")
    store.addPage(kept, 0)
    saving = store.add(state="confirming", created_at=(now() - timedelta(days=31)).isoformat())
    assert scanBatchTask.maintain(store) == {"removed": 1}
    assert old not in store.batches and saving in store.batches and kept in store.batches
    assert all(not path.startswith(f"p1/{old}-") for path in store.photos)
    assert any(path.startswith(f"p1/{kept}-") for path in store.photos)


def test_kpis_after_a_confirm_keep_charted_kpis(monkeypatch):
    from api.services.credits import creditConfig, creditService as creditModule
    from api.services.managementService import managementService
    generate = Mock()
    monkeypatch.setattr(managementService, "generateInsightsForProject", generate)
    monkeypatch.setattr(creditModule.creditService, "getRemainingTokens", lambda userId: 10_000)
    monkeypatch.setattr(creditConfig, "getOperationMinimum", lambda op: 100)
    scanBatchTask.generateKpis("p1", "u1")
    generate.assert_called_once_with(projectId="p1", preserveCharted=True, userId="u1")


def test_kpis_are_skipped_without_credits(monkeypatch):
    from api.services.credits import creditConfig, creditService as creditModule
    from api.services.managementService import managementService
    generate = Mock()
    monkeypatch.setattr(managementService, "generateInsightsForProject", generate)
    monkeypatch.setattr(creditModule.creditService, "getRemainingTokens", lambda userId: 5)
    monkeypatch.setattr(creditConfig, "getOperationMinimum", lambda op: 100)
    scanBatchTask.generateKpis("p1", "u1")
    generate.assert_not_called()


def test_reading_and_kpis_run_on_the_scans_queue_and_the_sweeps_are_scheduled():
    from nubrix.triggers.celery import celeryApp
    routes = celeryApp.conf.task_routes
    assert routes[scanBatchTask.PROCESS_TASK] == {"queue": "scans"}
    assert routes[scanBatchTask.KPI_TASK] == {"queue": "scans"}
    scheduled = {entry["task"] for entry in celeryApp.conf.beat_schedule.values()}
    assert {scanBatchTask.WATCHDOG_TASK, scanBatchTask.MAINTENANCE_TASK} <= scheduled
    task = celeryApp.tasks[scanBatchTask.PROCESS_TASK]
    assert task.acks_late and task.reject_on_worker_lost


def test_the_scans_worker_program_listens_on_the_scans_queue():
    text = open("supervisord.conf", encoding="utf-8").read()
    assert "[program:celery-scans]" in text and "-Q scans -n scans@%%h" in text


def test_sending_work_names_the_scans_queue():
    app = Mock()
    scanBatchTask.sendProcess(app, "b1")
    scanBatchTask.sendKpis(app, "p1", "u1")
    assert [c.kwargs["queue"] for c in app.send_task.call_args_list] == ["scans", "scans"]


def test_a_batch_started_after_sitting_open_for_a_while_is_not_taken_for_stuck():
    store = FakeStore()
    batchId = stale(store, "open")
    store.addPage(batchId, 0)
    assert store.start(batchId, 600) == "started"
    assert scanBatchTask.watch("app", store) == {"restarted": 0, "resent": 0, "failed": 0, "settled": 0}


def test_maintenance_forgets_page_usage_older_than_two_days():
    store = FakeStore()
    store.usage = [{"user_id": "u", "pages": 5, "started_at": now() - timedelta(days=3)},
                   {"user_id": "u", "pages": 2, "started_at": now() - timedelta(hours=1)}]
    scanBatchTask.maintain(store)
    assert [u["pages"] for u in store.usage] == [2]


# the automatic review, the reader's part: pages wait for it, and one job is sent once the draft is there
MIXED = {0: SALES, 1: {"rows": SALES["rows"][:2]}, 2: PageUnreadable(), 3: {"rows": WAGES}}  # page 1 is blurred


def scanned(monkeypatch, on, answers=MIXED, sendTask=None):
    """A batch read with the switch on or off, as (store, batchId, what was sent and the batch's state at that moment)."""
    store = FakeStore()
    store.reviewSwitch = on
    batchId = batchWith(store, len(answers))
    monkeypatch.setattr(scanDrafts, "photoSharpness", lambda photo: (5.0, 1.0) if photo == b"page-1" else (40.0, 1.2))
    task, sent = FakeTask(), []
    task.app.send_task = sendTask or (
        lambda name, args, queue, ignore_result: sent.append((name, args, queue, store.batches[batchId]["state"])))
    scanBatchTask.processBatch(task, batchId, store, FakeExtractor(answers))
    return store, batchId, sent


def reviewsOf(store, batchId):
    return [(p["page_result"] or {}).get("review") for p in store.pages(batchId)]


def test_with_the_switch_on_pages_wait_for_a_review_and_one_job_is_sent_after_ready(monkeypatch):
    store, batchId, sent = scanned(monkeypatch, on=True)
    assert reviewsOf(store, batchId) == [{"state": "waiting"}, {"state": "blurred"}, None, {"state": "other_register"}]
    assert sent == [("NubrixAI.reviewScanBatch", [batchId], "scan-reviews", "ready")]


def test_with_the_switch_off_nothing_is_marked_or_sent(monkeypatch):
    store, batchId, sent = scanned(monkeypatch, on=False)
    assert store.batches[batchId]["state"] == "ready"
    assert all("review" not in (p["page_result"] or {}) for p in store.pages(batchId))
    assert sent == []


def test_a_page_with_a_heading_and_no_rows_is_not_marked(monkeypatch):
    store, batchId, _ = scanned(monkeypatch, on=True, answers={0: {"headers": SALES["headers"]}, 2: {"rows": SALES["rows"]}, 1: PageUnreadable()})
    assert reviewsOf(store, batchId) == [None, None, {"state": "waiting"}]


def test_the_draft_is_the_same_with_the_switch_on_and_off(monkeypatch):
    drafts = [store.batches[batchId]["draft"] for store, batchId, _ in (scanned(monkeypatch, on) for on in (True, False))]
    assert drafts[0] == drafts[1]


def test_a_batch_whose_pages_are_all_blurred_sends_no_job(monkeypatch):
    store, batchId, sent = scanned(monkeypatch, on=True, answers={0: PageUnreadable(), 1: SALES})
    assert (store.batches[batchId]["state"], reviewsOf(store, batchId), sent) == ("ready", [None, {"state": "blurred"}], [])


def test_a_failed_send_leaves_the_batch_ready(monkeypatch):
    store, batchId, _ = scanned(monkeypatch, on=True, sendTask=Mock(side_effect=ConnectionError()))
    assert store.batches[batchId]["state"] == "ready"


def test_a_batch_that_did_not_become_ready_sends_no_job(monkeypatch):
    move = FakeStore.move
    monkeypatch.setattr(FakeStore, "move", lambda self, batchId, states, values: values["state"] != "ready" and move(self, batchId, states, values))
    store, batchId, sent = scanned(monkeypatch, on=True)
    assert (store.batches[batchId]["state"], sent) == ("processing", [])


def test_a_failed_batch_sends_no_job(monkeypatch):
    store, batchId, sent = scanned(monkeypatch, on=True, answers={0: SALES, 1: PageUnreadable(), 2: PageUnreadable()})
    assert (store.batches[batchId]["state"], sent) == ("failed", [])


# the automatic review, the job
HEADINGS, ROWS = ["Item", "Qty"], [["Tea", "7"], ["Rice", "2"]]
ISSUE = {"row": "r2", "column": "Qty", "problem": "misread", "seen": "3", "reason": "Photo shows 3, not 2"}
FOUND = {"row": 1, "col": 1, "problem": "misread", "seen": "3", "reason": "Check this cell against the photo."}


def reviewable(store, count, headings=HEADINGS, reviews=None, **values):
    """A ready batch whose pages have rows and wait for their review (or are in the given review states)."""
    store.reviewSwitch = True
    draft = buildDraft(headings, [{"index": i, "rows": ROWS} for i in range(count)]).draft
    batchId = store.add(state="ready", **{"draft": draft, **values})
    for i in range(count):
        store.addPage(batchId, i, photo=f"page-{i}".encode(), processed=True, page_result={
            "rows": copy.deepcopy(ROWS), "doubtful": [[0, 1]], "review": {"state": reviews[i] if reviews else "waiting"}})
    return batchId


def after(seconds, answer=()):
    async def slow():
        await asyncio.sleep(seconds)
        return answer if isinstance(answer, Exception) else list(answer)
    return slow


def down(text):
    error = ReadingServiceDown()
    error.__cause__ = RuntimeError(text)
    return error


def review(store, batchId, answers=None):
    """Run the job; the pages it asked about, and how long it took."""
    extractor, start = FakeExtractor(answers or {}), time.monotonic()
    scanBatchTask.reviewBatch(batchId, store, extractor)
    return [call[0] for call in extractor.calls], time.monotonic() - start


def states(store, batchId):
    return [r and r["state"] for r in reviewsOf(store, batchId)]


def test_each_waiting_page_is_checked_once_and_its_findings_are_stored():
    store = FakeStore()
    batchId = reviewable(store, 2)
    asked, _ = review(store, batchId, {0: [ISSUE], 1: [{**ISSUE, "row": "r9"}, {**ISSUE, "row": "r1"}]})
    assert sorted(asked) == [0, 1]
    assert [p["page_result"] for p in store.pages(batchId)] == [
        {"rows": ROWS, "doubtful": [[0, 1]], "review": {"state": "done", "findings": [found]}} for found in (FOUND, {**FOUND, "row": 0})]
    assert review(store, batchId)[0] == []


def test_a_row_the_photo_has_and_the_table_lacks_is_stored_as_a_finding():
    store = FakeStore()
    batchId = reviewable(store, 1)
    review(store, batchId, {0: {"photoRows": [["Tea", "7"], ["Salt", "1"], ["Rice", "2"]], "issues": []}})
    assert [(f["row"], f["col"], f["problem"]) for f in reviewsOf(store, batchId)[0]["findings"]] == [(0, None, "missing_row")]


def test_the_review_changes_nothing_on_the_batch():
    store = FakeStore()
    batchId = reviewable(store, 2)
    before = copy.deepcopy(store.batches[batchId])
    review(store, batchId, {0: [ISSUE], 1: PageUnreadable()})
    assert store.batches[batchId] == before


def test_two_columns_with_one_heading_are_told_apart():
    store = FakeStore()
    batchId = reviewable(store, 1, headings=["Amount", "Amount"])
    extractor = FakeExtractor({0: [{**ISSUE, "column": "Amount 2"}]})
    scanBatchTask.reviewBatch(batchId, store, extractor)
    assert extractor.calls == [(0, ["Amount", "Amount 2"], ROWS)]
    assert reviewsOf(store, batchId)[0]["findings"] == [FOUND]


def test_blurred_and_other_register_pages_are_not_sent():
    store = FakeStore()
    batchId = reviewable(store, 3, reviews=["blurred", "waiting", "other_register"])
    assert review(store, batchId)[0] == [1]
    assert states(store, batchId) == ["blurred", "done", "other_register"]


@pytest.mark.parametrize("fault", [PageUnreadable(), KeyError("x"), "no photo"])
def test_a_page_that_fails_leaves_the_others_alone(fault):
    store = FakeStore()
    batchId = reviewable(store, 2)
    if fault == "no photo":
        del store.photos[store.pagesOf[batchId][0]["storage_path"]]
    review(store, batchId, {0: fault} if isinstance(fault, Exception) else {})
    assert states(store, batchId) == ["failed", "done"]


def test_one_page_that_keeps_failing_costs_only_itself():
    store = FakeStore()
    batchId = reviewable(store, 12)
    asked, _ = review(store, batchId, {2: down("503 UNAVAILABLE")})
    assert sorted(asked) == list(range(12))
    assert states(store, batchId) == ["done", "done", "failed"] + ["done"] * 9


def test_the_second_such_page_ends_the_review():
    store = FakeStore()
    batchId = reviewable(store, 8)
    asked, seconds = review(store, batchId, {1: down("503 UNAVAILABLE"), 3: after(0.5, down("503 UNAVAILABLE")), 4: after(5)})
    assert states(store, batchId) == ["done", "failed", "done"] + ["failed"] * 5
    assert sorted(asked) == [0, 1, 2, 3, 4] and seconds < 2
    assert store.batches[batchId]["state"] == "ready"


@pytest.mark.parametrize("text", [
    "400 API key not valid", "429 Your prepayment credits are depleted. Please manage your project and billing.",
    "402 RESOURCE_EXHAUSTED. Your prepayment credits are depleted.",
    "429 You exceeded your current quota, please check your plan and billing details."])
def test_empty_credits_or_a_refused_key_end_it_at_once(text):
    store = FakeStore()
    batchId = reviewable(store, 6)
    asked, seconds = review(store, batchId, {0: after(0.1, down(text)), **{i: after(5) for i in range(1, 6)}})
    assert states(store, batchId) == ["failed"] * 6
    assert sorted(asked) == [0, 1] and seconds < 2


def test_findings_being_stored_when_the_review_stops_are_kept(monkeypatch):
    store = FakeStore()
    batchId = reviewable(store, 2)
    save = store.saveReview

    def slowly(batchId, index, result):
        time.sleep(0.8 if index == 1 else 0)
        return save(batchId, index, result)

    monkeypatch.setattr(store, "saveReview", slowly)
    review(store, batchId, {0: after(0.3, down("400 API key not valid")), 1: [ISSUE]})
    assert reviewsOf(store, batchId) == [{"state": "failed"}, {"state": "done", "findings": [FOUND]}]


def test_a_page_whose_findings_cannot_be_stored_is_failed(monkeypatch):
    store = FakeStore()
    batchId = reviewable(store, 3)
    save, faults = store.saveReview, [ConnectionError()]

    def once(batchId, index, result):
        if index == 1 and faults:
            raise faults.pop()
        return save(batchId, index, result)

    monkeypatch.setattr(store, "saveReview", once)
    review(store, batchId)
    assert states(store, batchId) == ["done", "failed", "done"]


@pytest.mark.parametrize("answer", [[], PageUnreadable()])
def test_a_second_copy_of_the_job_changes_no_stored_review_and_goes_on_with_its_other_pages(answer):
    store = FakeStore()
    batchId = reviewable(store, 5)

    async def second():
        store.saveReview(batchId, 0, {"rows": ROWS, "doubtful": [[0, 1]], "review": {"state": "done", "findings": [FOUND]}})
        return answer

    review(store, batchId, {0: second, 1: PageUnreadable()})
    assert states(store, batchId) == ["done", "failed", "done", "done", "done"]
    assert reviewsOf(store, batchId)[0]["findings"] == [FOUND]


def test_a_review_that_takes_too_long_is_stopped(monkeypatch):
    monkeypatch.setattr(scanDrafts, "REVIEW_WITHIN_SECONDS", 0.5)
    store = FakeStore()
    batchId = reviewable(store, 2)
    _, seconds = review(store, batchId, {1: after(5)})
    assert states(store, batchId) == ["done", "failed"] and seconds < 2


@pytest.mark.parametrize("values", [
    {"updated_at": (now() - timedelta(minutes=6)).isoformat()}, {"state": "confirming"}, {"state": "confirmed"},
    {"state": "failed"}, {"draft": None}, "gone", "off"])
def test_a_job_that_comes_too_late_or_for_nothing_asks_nothing(values):
    store = FakeStore()
    batchId = reviewable(store, 2)
    if values == "gone":
        store.delete(batchId)
    elif values == "off":
        store.reviewSwitch = False
    else:
        store.batches[batchId].update(values)
    before = copy.deepcopy((store.batches, store.pagesOf))
    assert review(store, batchId)[0] == []
    assert (store.batches, store.pagesOf) == before


@pytest.mark.parametrize("ending", ["confirmed", "discarded"])
def test_a_batch_confirmed_or_discarded_during_the_review_gets_nothing_back(monkeypatch, ending):
    alert = Mock()
    monkeypatch.setattr(scanBatchTask, "postSlackAlert", alert)
    store = FakeStore()
    batchId = reviewable(store, 12)

    async def end():
        if ending == "confirmed":
            store.clearPageResults(batchId)
            store.move(batchId, ("ready",), {"state": "confirmed", "draft": None})
        else:
            store.delete(batchId)
        return [ISSUE]

    asked, _ = review(store, batchId, {0: end})
    assert len(asked) <= 4
    assert all(p["page_result"] is None for p in store.pages(batchId))
    assert (batchId in store.batches) == (ending == "confirmed")
    alert.assert_not_called()


@pytest.mark.parametrize("answers,discarded,posts", [
    ({0: PageUnreadable(), 1: PageUnreadable()}, False, 1), ({0: PageUnreadable()}, False, 0),
    ({0: PageUnreadable(), 1: PageUnreadable()}, True, 0)])
def test_slack_hears_about_it_when_no_page_could_be_checked(monkeypatch, answers, discarded, posts):
    alert = Mock()
    monkeypatch.setattr(scanBatchTask, "postSlackAlert", alert)
    store = FakeStore()
    batchId = reviewable(store, 2)
    if discarded:
        async def gone():
            store.delete(batchId)
            return PageUnreadable()
        answers = {**answers, 0: gone}
    review(store, batchId, answers)
    assert [(c.args[0], c.args[2]) for c in alert.call_args_list] == [("scan_review_failing", 21600)] * posts


def test_the_log_has_counts_and_no_text_from_the_page():
    store = FakeStore()
    batchId = reviewable(store, 3)
    lines = []
    sink = logger.add(lines.append, format="{level} {message}")
    try:
        review(store, batchId, {0: [ISSUE], 1: KeyError("Rice Photo shows 3")})
    finally:
        logger.remove(sink)
    text = "".join(lines)
    assert re.search(rf"INFO scan: batch {batchId} review: 3 pages, 2 checked, 1 failed, 1 findings, \d+\.\d s\.", text)
    assert "Rice" not in text and "Photo shows" not in text


def test_reviews_have_their_own_queue_and_worker():
    from nubrix.triggers.celery import celeryApp
    assert celeryApp.conf.task_routes[scanBatchTask.REVIEW_TASK] == {"queue": "scan-reviews"}
    assert not celeryApp.tasks[scanBatchTask.REVIEW_TASK].acks_late  # a page that crashes the worker must not come back for ever
    config = configparser.RawConfigParser()
    config.read("supervisord.conf", encoding="utf-8")
    listening = {s: config[s]["command"] for s in config.sections() if "scan-reviews" in config[s].get("command", "")}
    assert list(listening) == ["program:celery-reviews"]
    assert "-Q scan-reviews -n reviews@%%h" in listening["program:celery-reviews"]
    assert "--prefetch-multiplier=1 " in listening["program:celery-reviews"]
    # supervisord stops one program after another, the main worker last: a review must not hold up billing and email
    assert config["program:celery-reviews"]["stopwaitsecs"] == "1"
