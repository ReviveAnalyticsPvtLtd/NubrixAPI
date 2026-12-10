"""Reading a batch, the watchdog, retention and KPIs after a confirm (handoff rev 2, §3.3, §5, §6)."""
import base64
from datetime import timedelta
from unittest.mock import Mock

import pytest
from celery.exceptions import Retry

from api.services.scanDrafts import MOSTLY_UNREAD, placeholderText
from nubrix.components.handwrittenTableExtractor import PageUnreadable, ReadingServiceDown
from nubrix.triggers.tasks import scanBatchTask
from test.scanFakes import FakeStore, now


class FakeExtractor:
    """Answers each page from `answers`, keyed by the page index in its photo; records the columns it was given."""

    settings = {"maxConcurrency": 2}

    def __init__(self, answers):
        self.answers = answers
        self.calls = []

    async def readPage(self, b64Image, columns=None):
        index = int(base64.b64decode(b64Image).decode().split("-")[1])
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
    batchId = batchWith(store, 2, state="processing")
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
    assert store.batches[batchId]["state"] == "processing"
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


@pytest.mark.parametrize("state", ["open", "ready", "failed", "confirmed"])
def test_a_batch_not_waiting_to_be_read_is_left_alone(state):
    store = FakeStore()
    batchId = batchWith(store, 1, state=state)
    extractor = FakeExtractor({})
    scanBatchTask.processBatch(FakeTask(), batchId, store, extractor)
    assert extractor.calls == [] and store.batches[batchId]["state"] == state


def stale(store, state, attempts=0):
    return store.add(state=state, attempts=attempts, last_progress_at=(now() - timedelta(minutes=20)).isoformat())


def test_the_watchdog_restarts_stuck_batches_then_fails_them(monkeypatch):
    store = FakeStore()
    sent = Mock()
    monkeypatch.setattr(scanBatchTask, "sendProcess", sent)
    restart = stale(store, "processing", attempts=1)
    giveUp = stale(store, "queued", attempts=3)
    fresh = store.add(state="processing")
    assert scanBatchTask.watch("app", store) == {"restarted": 1, "failed": 1, "released": 0}
    sent.assert_called_once_with("app", restart)
    assert store.batches[restart]["attempts"] == 2
    assert (store.batches[giveUp]["state"], store.batches[giveUp]["fail_reason"]) == ("failed", scanBatchTask.STUCK)
    assert store.batches[fresh]["state"] == "processing"


def test_the_watchdog_releases_a_confirm_that_crashed():
    store = FakeStore()
    batchId = stale(store, "confirming")
    assert scanBatchTask.watch("app", store)["released"] == 1
    assert store.batches[batchId]["state"] == "ready"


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
    assert scanBatchTask.watch("app", store) == {"restarted": 0, "failed": 0, "released": 0}


def test_maintenance_forgets_page_usage_older_than_two_days():
    store = FakeStore()
    store.usage = [{"user_id": "u", "pages": 5, "started_at": now() - timedelta(days=3)},
                   {"user_id": "u", "pages": 2, "started_at": now() - timedelta(hours=1)}]
    scanBatchTask.maintain(store)
    assert [u["pages"] for u in store.usage] == [2]

