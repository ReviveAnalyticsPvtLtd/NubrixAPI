"""
scanBatchTask.py

Celery task bodies of Photo-to-Data (handoff rev 2, §3.3, §5, §6), registered in nubrix/triggers/celery.py.
Reading and KPI tasks run on the `scans` queue (supervisord `celery-scans`), so they never hold the default
workers that run billing jobs, nor wait behind hours-long database imports.

One task reads a whole batch: the first page gives the register's columns, the rest are read against them,
`maxConcurrency` at a time. Only the delivery that moves a batch from queued to processing reads it, so extra
messages (a resent process call, a redelivery) read nothing. Every page's result is stored as soon as it is read
and the batch's progress time is kept fresh, so when a reader dies the watchdog queues the batch again within
minutes and the next reader skips what is done.

When the switch is on, a ready batch's pages are compared with their photos once more (`reviewBatch`), on a queue and
worker of their own (`celery-reviews`), so a review never takes a place from a scan. It only stores what it found.

The default worker, beat and the API import this module, so services and the AI stack are imported only
inside the task bodies.
"""

__all__ = [
    "KPI_TASK", "MAINTENANCE_TASK", "PROCESS_TASK", "REVIEW_QUEUE", "REVIEW_TASK", "SCAN_TASK_OPTIONS", "WATCHDOG_TASK",
    "generateKpis", "maintain", "processBatch", "reviewBatch", "sendKpis", "sendProcess", "sendReview", "watch",
]

import asyncio
import base64
import time
from datetime import datetime, timedelta, timezone

from celery.exceptions import Retry

from utils.logger import logger
from utils.slackAlert import postSlackAlert

PROCESS_TASK = "NubrixAI.processScanBatch"
KPI_TASK = "NubrixAI.scanBatchKpis"
WATCHDOG_TASK = "NubrixAI.scanBatchWatchdog"
MAINTENANCE_TASK = "NubrixAI.scanBatchMaintenance"
REVIEW_TASK = "NubrixAI.reviewScanBatch"
SCAN_QUEUE = "scans"
REVIEW_QUEUE = "scan-reviews"
# acks_late with reject_on_worker_lost: a batch whose worker died is delivered again and resumes from its pages.
SCAN_TASK_OPTIONS = {"bind": True, "ignore_result": True, "acks_late": True, "reject_on_worker_lost": True}

SERVICE_DOWN = "We couldn't reach the reading service. Please try again."
STUCK = "We couldn't finish reading this batch. Please try again."
_SERVICE_RETRIES, _SERVICE_RETRY_SECONDS = 3, 60
_HEADER_TRIES = 3
_STALLED_AFTER = timedelta(minutes=3)  # a live reader records progress every _PROGRESS_EVERY, even inside one slow page
_PROGRESS_EVERY = timedelta(seconds=30)
_CONFIRM_STUCK_AFTER = timedelta(minutes=15)  # a confirm writes the table and its metadata, which can take minutes
_MAX_ATTEMPTS = 3
_KEEP_FOR = timedelta(days=30)
_REVIEW_ALERT = (":warning: The automatic check of a scanned register could not check a single page. The scan itself is "
                 "fine. The backend log says why. This alert repeats at most every 6 hours.")
_REVIEW_ALERT_SECONDS = 6 * 3600


def sendProcess(app, batchId: str) -> None:
    app.send_task(PROCESS_TASK, args=[batchId], queue=SCAN_QUEUE, ignore_result=True)


def sendKpis(app, projectId: str, userId: str) -> None:
    app.send_task(KPI_TASK, args=[projectId, userId], queue=SCAN_QUEUE, ignore_result=True)


def sendReview(app, batchId: str) -> None:
    app.send_task(REVIEW_TASK, args=[batchId], queue=REVIEW_QUEUE, ignore_result=True)


class _BatchGone(Exception):
    """The batch was discarded while it was being read, or confirmed or discarded while it was reviewed."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _store():
    from api.services.scanBatchStore import scanBatchStore
    return scanBatchStore


def _extractor(projectId: str, userId: str):
    from nubrix.components.handwrittenTableExtractor import HandwrittenTableExtractor
    return HandwrittenTableExtractor(projectId=projectId, userId=userId)


# reading
def processBatch(task, batchId: str, store=None, extractor=None) -> None:
    """Read every unread page of a batch, then store its draft (ready) or its reason (failed)."""
    from nubrix.components.handwrittenTableExtractor import ReadingServiceDown
    from api.services.scanDrafts import buildDraft

    store = store or _store()
    row = store.get(batchId)
    if row is None or row["state"] != "queued" or not store.move(
            batchId, ("queued",), {"state": "processing", "last_progress_at": _now().isoformat()}):
        logger.info(f"scan: batch {batchId} is not waiting to be read ({row and row['state']}); nothing to do.")
        return
    extractor = extractor or _extractor(row["project_id"], row["user_id"])
    try:
        columns = asyncio.run(_whileRecordingProgress(store, batchId, _readPages(store, batchId, extractor, store.reviewOn())))
        stored = store.pages(batchId)
        pages = [_draftPage(p) for p in stored]
    except Retry:
        raise
    except _BatchGone:
        logger.info(f"scan: batch {batchId} was discarded while it was read.")
        return
    except ReadingServiceDown:
        if task is not None and task.request.retries < _SERVICE_RETRIES:
            # queued again, so the retry's delivery can claim it
            store.move(batchId, ("processing",), {"state": "queued", "last_progress_at": _now().isoformat()})
            raise task.retry(countdown=_SERVICE_RETRY_SECONDS, max_retries=_SERVICE_RETRIES)
        store.move(batchId, ("queued", "processing"), {"state": "failed", "fail_reason": SERVICE_DOWN})
        logger.error(f"scan: batch {batchId} failed: the reading service stayed unreachable.")
        return
    outcome = buildDraft(columns, pages)
    if outcome.state == "failed":
        store.move(batchId, ("processing",), {"state": "failed", "fail_reason": outcome.reason})
    elif store.move(batchId, ("processing",), {"state": "ready", "draft": outcome.draft}) and outcome.draft and task is not None:
        _askForReview(task.app, batchId, stored)
    unread = sum(1 for p in pages if p["unread"])
    logger.info(f"scan: batch {batchId} {outcome.state}: {len(pages)} pages, {unread} unread.")


def _askForReview(app, batchId: str, pages: list[dict]) -> None:
    """Have the ready batch's waiting pages checked. The scan is done, so a message that cannot be sent changes nothing."""
    if not any((p.get("page_result") or {}).get("review") == {"state": "waiting"} for p in pages):
        return
    try:
        sendReview(app, batchId)
    except Exception as e:
        logger.warning(f"scan: the review of batch {batchId} could not be queued ({type(e).__name__}).")


def _draftPage(page: dict) -> dict:
    result = page.get("page_result") or {}
    return {"index": page["page_index"], "unread": bool(page.get("unread")),
            "rows": result.get("rows") or [], "doubtful": result.get("doubtful") or []}


async def _whileRecordingProgress(store, batchId: str, work):
    """Run work, recording progress every _PROGRESS_EVERY so the watchdog sees the reader is alive: one dense page
    and a retry can take longer than _STALLED_AFTER (real photos took up to 113 s a read)."""
    async def beat() -> None:
        while True:
            await asyncio.sleep(_PROGRESS_EVERY.total_seconds())
            try:
                await asyncio.to_thread(store.touch, batchId)
            except Exception as e:  # a missed beat is retried on the next one; the read goes on
                logger.warning(f"scan: batch {batchId} progress was not recorded ({type(e).__name__}).")

    heartbeat = asyncio.create_task(beat())
    try:
        return await work
    finally:
        heartbeat.cancel()


async def _readPages(store, batchId: str, extractor, reviewing: bool) -> list[str]:
    """Read the batch's unprocessed pages and return the register's columns ([] when no heading was found).

    When `reviewing`, each page with rows is stored as waiting for its review, or with the reason it gets none: every
    cell of a blurred page or one of another register is highlighted already.
    """
    from api.services import scanDrafts
    from api.services.scanDrafts import mostlyDoubtful, otherRegister, pageRows
    from nubrix.components.handwrittenTableExtractor import PageUnreadable

    pages = await asyncio.to_thread(store.pages, batchId)
    if not pages:
        raise _BatchGone()

    headed = next((p["page_result"] for p in pages if p.get("page_result") and p["page_result"].get("headers")), {})
    columns = headed.get("headers", [])
    headingRows = list(headed.get("rows", []))  # the rows of the page that gave the heading: what later pages should look like
    waiting = [p for p in pages if not p["processed"]]

    settings = getattr(extractor, "settings", {})

    def blurred(photo: bytes) -> bool:
        """Heavy blur makes digits look alike (299 read as 249) without the model doubting them: highlight such a page."""
        try:
            weakest, ratio = scanDrafts.photoSharpness(photo)
        except Exception:  # advisory only: a photo it cannot measure is read as usual
            return False
        return weakest < settings.get("blurWeakest", 8.0) or ratio > settings.get("blurRatio", 3.0)

    async def readOne(page: dict, known: list[str]) -> list[str]:
        try:
            photo = await asyncio.to_thread(store.downloadPhoto, page["storage_path"])
        except Exception:
            if await asyncio.to_thread(store.get, batchId) is None:
                raise _BatchGone()
            raise
        try:
            read = await extractor.readPage(base64.b64encode(photo).decode("ascii"), known or None)
        except PageUnreadable:
            await asyncio.to_thread(store.savePage, batchId, page["page_index"], None, True)
            return []
        headers = known or read["headers"]
        rows, doubtful = pageRows(read["rows"], len(headers), read["doubtful"]) if headers else ([], [])
        if mostlyDoubtful(rows, read["doubtful"]) or (known and not rows):
            logger.info(f"scan: batch {batchId} page {page['page_index']} was mostly guessed or had no rows; shown as unread.")
            await asyncio.to_thread(store.savePage, batchId, page["page_index"], None, True)
            return []
        review = "waiting"
        if known and otherRegister(headingRows, rows):
            review = "other_register"
            logger.info(f"scan: batch {batchId} page {page['page_index']} does not match the heading's columns; all of it highlighted.")
            doubtful = [[r, c] for r in range(len(rows)) for c in range(len(headers))]
        elif await asyncio.to_thread(blurred, photo):
            review = "blurred"
            logger.info(f"scan: batch {batchId} page {page['page_index']} photo is out of focus or smeared; all of it highlighted.")
            doubtful = [[r, c] for r in range(len(rows)) for c in range(len(headers))]
        result = {"rows": rows, "doubtful": doubtful}
        if reviewing and rows:
            result["review"] = {"state": review}
        if not known:
            result["headers"] = headers
            headingRows[:] = rows
        await asyncio.to_thread(store.savePage, batchId, page["page_index"], result, False)
        return headers

    tries = 0
    while not columns and waiting and tries < _HEADER_TRIES:
        columns = await readOne(waiting.pop(0), [])
        tries += 1
    if not columns:
        return []
    limit = asyncio.Semaphore(max(1, int(getattr(extractor, "settings", {}).get("maxConcurrency", 5))))

    async def bounded(page):
        async with limit:
            await readOne(page, columns)

    try:
        async with asyncio.TaskGroup() as group:
            for page in waiting:
                group.create_task(bounded(page))
    except BaseExceptionGroup as group:
        raise _first(group)
    return columns


def _first(group: BaseExceptionGroup) -> BaseException:
    """The batch-level fault inside a task group's errors: a discard first, then an unreachable model, else any."""
    from nubrix.components.handwrittenTableExtractor import ReadingServiceDown
    leaves = []

    def walk(error):
        if isinstance(error, BaseExceptionGroup):
            for inner in error.exceptions:
                walk(inner)
        else:
            leaves.append(error)
    walk(group)
    for kind in (_BatchGone, ReadingServiceDown):
        for error in leaves:
            if isinstance(error, kind):
                return error
    return leaves[0]


# the automatic review
def reviewBatch(batchId: str, store=None, extractor=None) -> None:
    """Compare a ready batch's waiting pages with their photos and store on each page what should be checked. The batch
    itself is never written to. Runs once: a lost review is not repeated, `status` stops waiting after five minutes."""
    from api.services.scanDrafts import reviewSecondsLeft

    start = time.monotonic()
    store = store or _store()
    row = store.get(batchId, withDraft=True)
    seconds = reviewSecondsLeft(row["updated_at"]) if row else 0
    if seconds <= 0 or row["state"] != "ready" or not row["draft"] or not store.reviewOn():
        logger.info(f"scan: batch {batchId} is not waiting for a review ({row and row['state']}); nothing to do.")
        return
    pages = [p for p in store.pages(batchId) if (p["page_result"] or {}).get("review") == {"state": "waiting"}]
    if not pages:
        return
    extractor = extractor or _extractor(row["project_id"], row["user_id"])
    try:
        checked = asyncio.run(_reviewPages(store, batchId, row["draft"]["columns"], pages, extractor, seconds))
        for page in pages:
            if page["page_index"] not in checked:
                _markUnchecked(store, batchId, page)
    except _BatchGone:
        logger.info(f"scan: batch {batchId} was confirmed or discarded while it was reviewed.")
        return
    line = (f"scan: batch {batchId} review: {len(pages)} pages, {len(checked)} checked, {len(pages) - len(checked)} failed, "
            f"{sum(checked.values())} findings, {time.monotonic() - start:.1f} s.")
    if checked:
        logger.info(line)
    else:
        logger.error(line)
        postSlackAlert("scan_review_failing", _REVIEW_ALERT, _REVIEW_ALERT_SECONDS)


async def _reviewPages(store, batchId: str, columns: list[str], pages: list[dict], extractor, seconds: float) -> dict[int, int]:
    """Check the pages, `maxConcurrency` at a time, and return how many findings each checked page has.

    One page that fails costs only itself. The review stops when its time is over, when the model refuses the key, the
    quota or the credits, and at the second page the model keeps failing on: the others would most likely fail too.
    """
    from api.services.scanDrafts import pageFindings
    from nubrix.components.handwrittenTableExtractor import ReadingServiceDown, modelRefused

    checked: dict[int, int] = {}
    unreachable = 0
    limit = asyncio.Semaphore(max(1, int(extractor.settings.get("maxConcurrency", 5))))

    async def check(page: dict) -> None:
        nonlocal unreachable
        index, result = page["page_index"], page["page_result"]
        try:
            photo = await asyncio.to_thread(store.downloadPhoto, page["storage_path"])
            answer = await extractor.reviewPage(base64.b64encode(photo).decode("ascii"), columns, result["rows"])
            findings = pageFindings(columns, result["rows"], answer["issues"], answer.get("photoRows"))
            # Counted before it is stored: a stop cannot end a save that has begun, and must not mark its page as failed.
            checked[index] = len(findings)
            stored = await asyncio.to_thread(store.saveReview, batchId, index, {**result, "review": {"state": "done", "findings": findings}})
        except Exception as e:
            checked.pop(index, None)
            logger.warning(f"scan: batch {batchId} page {index} could not be reviewed ({type(e).__name__}).")
            if isinstance(e, ReadingServiceDown):
                unreachable += 1
                if unreachable == 2 or modelRefused(e):
                    raise
            return
        if not stored:
            raise _BatchGone()

    async def bounded(page: dict) -> None:
        async with limit:
            await check(page)

    try:
        async with asyncio.timeout(seconds), asyncio.TaskGroup() as group:
            for page in pages:
                group.create_task(bounded(page))
    except TimeoutError:
        logger.warning(f"scan: batch {batchId} review took too long and was stopped.")
    except BaseExceptionGroup as group:
        error = _first(group)
        if not isinstance(error, ReadingServiceDown):
            raise error
        logger.warning(f"scan: batch {batchId} review was stopped: the model is not available.")
    return checked


def _markUnchecked(store, batchId: str, page: dict) -> None:
    try:
        stored = store.saveReview(batchId, page["page_index"], {**page["page_result"], "review": {"state": "failed"}})
    except Exception as e:  # the page stays waiting, and counts as failed once the review's time is over
        logger.warning(f"scan: batch {batchId} page {page['page_index']} could not be marked as unchecked ({type(e).__name__}).")
        return
    if not stored:
        raise _BatchGone()


# sweeps
def watch(app, store=None, now: datetime | None = None) -> dict:
    """Queue again batches whose reader died (failing them after three tries), resend queued batches whose message
    was lost or is still waiting, and settle confirms that stopped."""
    store = store or _store()
    now = now or _now()
    stamp = now.isoformat()
    restarted = resent = failed = settled = 0
    for batch in store.inFlightBefore(("queued", "processing"), (now - _STALLED_AFTER).isoformat()):
        batchId = batch["batch_id"]
        try:
            if batch["state"] == "queued":
                # waiting for a free reader, or its message was lost: send it again, which never reads it twice
                if store.move(batchId, ("queued",), {"last_progress_at": stamp}):
                    sendProcess(app, batchId)
                    resent += 1
            elif batch["attempts"] >= _MAX_ATTEMPTS:
                if store.move(batchId, ("processing",), {"state": "failed", "fail_reason": STUCK}):
                    failed += 1
            elif store.move(batchId, ("processing",), {"state": "queued", "attempts": batch["attempts"] + 1, "last_progress_at": stamp}):
                sendProcess(app, batchId)
                restarted += 1
        except Exception as e:
            logger.error(f"scan watchdog: batch {batchId} could not be handled ({type(e).__name__}).")
    for batch in store.inFlightBefore(("confirming",), (now - _CONFIRM_STUCK_AFTER).isoformat()):
        # A confirm that stopped. If its table was saved, the batch is confirmed; else _writeTable gave back the
        # name's claims and the draft is offered again.
        try:
            name = batch.get("confirmed_table_name")
            if name and store.tableSaved(batch["project_id"], name):
                done = store.move(batch["batch_id"], ("confirming",), {"state": "confirmed", "draft": None})
            else:
                done = store.move(batch["batch_id"], ("confirming",), {"state": "ready", "confirmed_table_name": None})
            settled += bool(done)
        except Exception as e:
            logger.error(f"scan watchdog: confirm of batch {batch['batch_id']} could not be settled ({type(e).__name__}).")
    if restarted or resent or failed or settled:
        logger.info(f"scan watchdog: restarted {restarted}, resent {resent}, failed {failed}, settled {settled}.")
    return {"restarted": restarted, "resent": resent, "failed": failed, "settled": settled}


def maintain(store=None, now: datetime | None = None) -> dict:
    """Remove batches older than 30 days with their photos, confirmed ones included (their table stays)."""
    store = store or _store()
    moment = now or _now()
    cutoff = (moment - _KEEP_FOR).isoformat()
    try:
        store.pruneUsage((moment - timedelta(days=2)).isoformat())
    except Exception as e:
        logger.error(f"scan maintenance: old page usage could not be pruned ({type(e).__name__}).")
    removed = 0
    for batch in store.createdBefore(cutoff):
        try:
            store.removeBatchPhotos(batch["project_id"], batch["batch_id"])
            store.delete(batch["batch_id"])
            removed += 1
        except Exception as e:
            logger.error(f"scan maintenance: batch {batch['batch_id']} could not be removed ({type(e).__name__}).")
    logger.info(f"scan maintenance: removed {removed} old batch(es).")
    return {"removed": removed}


# KPIs after a confirm (handoff §6 step 8): what the web app's generateKpis call does after an import
def generateKpis(projectId: str, userId: str) -> None:
    from api.services.credits.creditConfig import getOperationMinimum
    from api.services.credits.creditService import creditService
    from api.services.managementService import managementService

    try:
        if creditService.getRemainingTokens(userId) < getOperationMinimum("insight_generation"):
            logger.info(f"scan: KPIs for project {projectId} skipped: not enough credits.")
            return
        managementService.generateInsightsForProject(projectId=projectId, preserveCharted=True, userId=userId)
        logger.info(f"scan: KPIs regenerated for project {projectId}.")
    except Exception as e:
        logger.error(f"scan: KPI generation for project {projectId} failed ({type(e).__name__}).")
