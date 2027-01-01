"""
scanBatchService.py

What the photo-to-data routes do (handoff rev 2, §4 and §6). Synchronous: the routes run these with
asyncio.to_thread. Every refusal is a CustomException carrying the errorCode the mobile client matches.
"""

__all__ = ["ScanBatchService", "scanBatchService", "MAX_PAGE_BYTES", "PHOTO_TOO_LARGE"]

import time
import uuid
from datetime import datetime, timezone

import fitz
from fastapi import HTTPException

from api.commons import requireProjectOwner, updateProjectModifiedAt
from api.services.scanBatchStore import scanBatchStore
from api.services.scanDrafts import ConfirmRefused, confirmFrame, reviewAnswer, reviewSecondsLeft, validateConfirm
from utils.exceptionHandler import CustomException
from utils.logger import logger

MAX_PAGE_BYTES = 3 * 1024 * 1024
MAX_PAGE_SIDE = 4096  # the app sends at most 2000 px; decoding is capped well before memory is at risk
UNKNOWN_BATCH = "Unknown batch."
UNKNOWN_PROJECT = "Unknown project."
ALREADY_CONFIRMED = "This batch is already confirmed."
STILL_PROCESSING = "Still reading the pages."
UPLOADS_CLOSED = "This batch is already being read."
DEGENERATE = "We couldn't clearly read this batch. Try rescanning the pages."
NAME_EXISTS = "A table with this name already exists in the project."
PHOTO_TOO_LARGE = "This page photo is too large. Please retake it."
_ETA_AFTER_PAGES = 3


def _refuse(status: int, code: str, message: str, detail: str | None = None) -> CustomException:
    return CustomException(ValueError(detail or message), statusCode=status, uiMessage=message, errorCode=code)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _jpegSize(data: bytes) -> tuple[int, int] | None:
    """(width, height) from a whole JPEG's frame header, without decoding it; None when it is not a JPEG, or one
    cut short (no end marker after its image data: the photo stopped uploading and its last rows are missing)."""
    if not data.startswith(b"\xff\xd8"):
        return None
    i, size = 2, None
    while i + 4 <= len(data):
        if data[i] != 0xFF:
            return None
        marker = data[i + 1]
        if marker == 0xFF:
            i += 1
            continue
        if marker == 0xDA:  # image data: an end marker can only appear in it as the real end
            return size if size and data.find(b"\xff\xd9", i) != -1 else None
        length = int.from_bytes(data[i + 2:i + 4], "big")
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC) and i + 9 <= len(data):
            size = int.from_bytes(data[i + 7:i + 9], "big"), int.from_bytes(data[i + 5:i + 7], "big")
        i += 2 + length
    return None


def _isUuid(value: str) -> bool:
    try:
        uuid.UUID(str(value))
        return True
    except ValueError:
        return False


def _iso(value) -> str:
    """Postgres timestamps as ISO-8601 in UTC with a Z."""
    text = str(value)
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text
    return moment.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


class ScanBatchService:
    def __init__(self, store=scanBatchStore, settings=None):
        self.store = store
        self._settings = settings

    @property
    def settings(self) -> dict:
        if self._settings is None:
            from nubrix.components.handwrittenTableExtractor import scanSettings
            self._settings = scanSettings()
        return self._settings

    # ownership
    @staticmethod
    def _ownProject(projectId: str, user, missing: str) -> None:
        """The owner check, with its PROJECT_NOT_FOUND answered as the contract's NOT_FOUND."""
        try:
            requireProjectOwner(projectId, user)
        except HTTPException as e:
            if isinstance(e.detail, dict) and e.detail.get("errorCode") == "PROJECT_NOT_FOUND":
                raise _refuse(404, "NOT_FOUND", missing, f"scan: project {projectId} not owned by {user.userId}")
            raise

    def _ownBatch(self, batchId: str, user, withDraft: bool = False) -> dict:
        row = self.store.get(batchId, withDraft) if _isUuid(batchId) else None
        if row is None:
            raise _refuse(404, "NOT_FOUND", UNKNOWN_BATCH, f"scan: batch {batchId} not found")
        self._ownProject(row["project_id"], user, UNKNOWN_BATCH)
        return row

    # §4.1; the route has checked the caller owns the project
    def createBatch(self, projectId: str, user) -> dict:
        return {"batchId": self.store.create(projectId, user.userId)}

    # §4.2
    def uploadPage(self, batchId: str, user, index, data: bytes | None) -> dict:
        try:
            pageIndex = int(str(index).strip())
        except (TypeError, ValueError):
            pageIndex = -1
        if not 0 <= pageIndex <= 149:
            raise _refuse(400, "BAD_REQUEST", "A batch can hold at most 150 pages.", f"scan: bad page index {index!r}")
        if not data:
            raise _refuse(400, "BAD_REQUEST", "The page photo is missing. Please upload it again.")
        if len(data) > MAX_PAGE_BYTES:
            raise _refuse(400, "BAD_REQUEST", PHOTO_TOO_LARGE)
        if not self._isImage(data):
            raise _refuse(400, "BAD_REQUEST", "This page photo could not be read. Please retake it.")
        row = self._ownBatch(batchId, user)
        if row["state"] != "open":
            raise _refuse(409, "UPLOADS_CLOSED", UPLOADS_CLOSED)
        path = f"{row['project_id']}/{batchId}-{pageIndex}-{uuid.uuid4().hex}.jpg"
        self.store.uploadPhoto(path, data)
        try:
            outcome, replaced = self.store.putPage(batchId, pageIndex, path)
        except Exception:
            self._removeQuietly([path])
            raise
        if outcome != "ok":
            self._removeQuietly([path])
            if outcome == "missing":
                raise _refuse(404, "NOT_FOUND", UNKNOWN_BATCH)
            raise _refuse(409, "UPLOADS_CLOSED", UPLOADS_CLOSED, f"scan: page {pageIndex} after batch {batchId} closed")
        if replaced:
            self._removeQuietly([replaced])
        return {"pageId": f"{batchId}:{pageIndex}", "index": pageIndex}

    @staticmethod
    def _isImage(data: bytes) -> bool:
        """A JPEG that decodes: the photo is stored and sent to the model as image/jpeg."""
        size = _jpegSize(data)
        if size is None or not all(0 < side <= MAX_PAGE_SIDE for side in size):
            return False
        try:
            return fitz.Pixmap(data).width > 0
        except Exception:
            return False

    # §4.3
    def startProcessing(self, batchId: str, user, enqueue) -> dict:
        self._ownBatch(batchId, user)
        outcome = self.store.start(batchId, self.settings["dailyPageLimit"])
        if outcome in ("started", "queued"):
            # Sent again while queued, so a retry after a failed send gets the batch read. Only one delivery
            # can claim a queued batch, so extra messages read nothing.
            enqueue(batchId)
            return {"state": "queued"}
        if outcome == "empty":
            raise _refuse(400, "BAD_REQUEST", "Upload at least one page before the batch is read.")
        if outcome == "limit":
            raise _refuse(400, "BAD_REQUEST", "You've reached today's scanning limit. Please try again tomorrow.")
        if outcome == "missing":
            raise _refuse(404, "NOT_FOUND", UNKNOWN_BATCH)
        if outcome in ("confirming", "confirmed"):
            raise _refuse(409, "ALREADY_CONFIRMED", ALREADY_CONFIRMED)
        return {"state": outcome}

    # §4.4: one read, nothing written. Polled every 1.25 s, so ownership is the batch's own user (only the project's
    # owner can create a batch, and a project's owner never changes) rather than a second lookup per poll.
    def getStatus(self, batchId: str, user) -> dict:
        row = self.store.status(batchId) if _isUuid(batchId) else None
        if row is None or str(row["user_id"]) != str(user.userId):
            raise _refuse(404, "NOT_FOUND", UNKNOWN_BATCH)
        state = "ready" if row["state"] in ("confirming", "confirmed") else row["state"]
        answer = {"batchId": batchId, "state": state,
                  "pagesProcessed": int(row["pages_processed"]), "pageCount": int(row["page_count"])}
        if state == "failed":
            answer["reason"] = row.get("fail_reason") or DEGENERATE
        eta = self._eta(row)
        if state in ("queued", "processing") and eta is not None:
            answer["etaSeconds"] = eta
        review = self._review(batchId) if row["state"] == "ready" else None
        if review:
            answer["reviewState"] = review["state"]
        return answer

    @staticmethod
    def _eta(row: dict) -> int | None:
        done, total, started = int(row["pages_processed"]), int(row["page_count"]), row.get("processing_started_at")
        if done < _ETA_AFTER_PAGES or not started:
            return None
        try:
            elapsed = (datetime.now(timezone.utc) - datetime.fromisoformat(str(started).replace("Z", "+00:00"))).total_seconds()
        except ValueError:
            return None
        return max(0, round(elapsed * (total - done) / done))

    # §4.5
    def getResult(self, batchId: str, user) -> dict:
        row = self._ownBatch(batchId, user, withDraft=True)
        state, draft = row["state"], row.get("draft")
        if state in ("confirming", "confirmed"):
            raise _refuse(409, "ALREADY_CONFIRMED", ALREADY_CONFIRMED)
        if state == "failed" or (state == "ready" and not draft):
            raise _refuse(422, "DEGENERATE_RESULT", DEGENERATE)
        if state != "ready":
            raise _refuse(409, "STILL_PROCESSING", STILL_PROCESSING)
        review = self._review(batchId, draft)
        return {"batchId": batchId, **draft, **({"review": review} if review else {})}

    def _review(self, batchId: str, draft: dict | None = None) -> dict | None:
        """What the automatic review found in a ready batch, or None: a review never breaks the call that shows it."""
        try:
            if not self.store.reviewOn():
                return None
            pages = self.store.reviews(batchId)
            if draft is None:  # `status` needs the state alone; without the draft's rows a finding has no place
                pages = [{**p, "review": p["review"] and {"state": p["review"]["state"]}} for p in pages]
            waiting = any(p["review"] and p["review"]["state"] == "waiting" for p in pages)
            late = waiting and reviewSecondsLeft(self.store.get(batchId)["updated_at"]) <= 0
            return reviewAnswer(pages, draft["provenance"] if draft else [], late)
        except Exception as e:
            logger.warning(f"scan: the review of batch {batchId} could not be shown ({type(e).__name__}).")
            return None

    # §4.6; the route has checked the caller owns the project
    def listOpen(self, projectId: str, user) -> dict:
        return {"batches": [
            {"batchId": str(b["batch_id"]), "state": b["state"], "pageCount": int(b["page_count"]), "updatedAt": _iso(b["updated_at"])}
            for b in self.store.openBatches(projectId, user.userId)
        ]}

    # §4.7: idempotent
    def discard(self, batchId: str, user) -> dict:
        row = self.store.get(batchId) if _isUuid(batchId) else None
        if row is None:
            return {"removed": True}
        self._ownProject(row["project_id"], user, UNKNOWN_BATCH)
        if row["state"] not in ("confirming", "confirmed"):
            # photos first: if storage fails the row stays, the call answers 503, and a retry or maintenance finishes
            self.store.removeBatchPhotos(row["project_id"], batchId)
            self.store.delete(batchId)
        return {"removed": True}

    # §4.8 and §6
    def confirm(self, batchId: str, user, body, enqueueKpis) -> dict:
        from api.services.dataLoadService import dataLoadService
        try:
            requested, columns, rows = validateConfirm(body)
            frame = confirmFrame(columns, rows)
            if frame.empty:
                raise ConfirmRefused("The table has no rows to save.")
            tableName = dataLoadService._sanitizeName(requested)
            if not tableName:
                raise ConfirmRefused("Please give the table a name with letters or numbers.")
        except ConfirmRefused as refused:
            raise _refuse(400, "BAD_REQUEST", refused.message)
        row = self._ownBatch(batchId, user)
        projectId = row["project_id"]
        if not self.store.move(batchId, ("ready",), {"state": "confirming", "last_progress_at": _now(), "confirmed_table_name": tableName}):
            raise self._confirmRefusal(batchId)
        try:
            try:
                claims = dataLoadService._acceptTableName(projectId, tableName)
            except CustomException as e:
                if e.statusCode == 409:
                    raise _refuse(409, "TABLE_NAME_EXISTS", NAME_EXISTS, f"scan: table name {tableName!r} taken in {projectId}")
                raise
            from utils.storedTables import writeStoredTableToPath
            dataLoadService._writeTable(
                projectId, tableName, claims,
                lambda path: writeStoredTableToPath(dataLoadService._sanitizeDfForParquet(frame), projectId, tableName, path),
            )
        except Exception:
            self.store.move(batchId, ("confirming",), {"state": "ready", "confirmed_table_name": None})
            raise
        # The table is saved: nothing after this point may turn the answer into an error.
        try:
            updateProjectModifiedAt(projectId)
        except Exception as e:
            logger.error(f"scan: project {projectId} modified time not updated after saving {tableName!r} ({type(e).__name__}).")
        try:
            from api.services.managementService import managementService
            managementService.generateMetadataForTables(projectId=projectId, tableNames=[tableName], userId=user.userId)
        except Exception as e:
            dataLoadService._logMetadataFailure("scan", [tableName], e)
        self._markConfirmed(batchId, projectId, tableName)
        try:
            enqueueKpis(projectId, user.userId)
        except Exception as e:
            logger.error(f"scan: KPI generation for project {projectId} could not be queued ({type(e).__name__}).")
        self._tidyQuietly(batchId, projectId)
        return {"tableName": tableName}

    def _markConfirmed(self, batchId: str, projectId: str, tableName: str) -> None:
        for attempt in range(3):
            try:
                self.store.move(batchId, ("confirming",), {"state": "confirmed", "draft": None})
                return
            except Exception as e:
                failure = e
                if attempt < 2:
                    time.sleep(0.5 * (attempt + 1))
        logger.error(f"scan: batch {batchId} saved as {tableName!r} in project {projectId} but not marked confirmed "
                     f"({type(failure).__name__}); the watchdog finds the saved table and marks it.")

    def _confirmRefusal(self, batchId: str) -> CustomException:
        row = self.store.get(batchId)
        state = row["state"] if row else None
        if state is None:
            return _refuse(404, "NOT_FOUND", UNKNOWN_BATCH)
        if state in ("confirming", "confirmed"):
            return _refuse(409, "ALREADY_CONFIRMED", ALREADY_CONFIRMED)
        if state == "failed":
            return _refuse(422, "DEGENERATE_RESULT", DEGENERATE)
        return _refuse(409, "STILL_PROCESSING", STILL_PROCESSING)

    # Photo removal that may fail quietly: the batch row still names them, so maintenance removes them after 30 days.
    def _removeQuietly(self, paths: list[str]) -> None:
        try:
            self.store.removePhotos(paths)
        except Exception as e:
            logger.warning(f"scan: could not remove {len(paths)} page photo(s) ({type(e).__name__}).")

    def _tidyQuietly(self, batchId: str, projectId: str) -> None:
        """A confirmed batch's photos and page results are no longer needed; maintenance removes any left after 30 days."""
        try:
            self.store.removeBatchPhotos(projectId, batchId)
            self.store.clearPageResults(batchId)
        except Exception as e:
            logger.warning(f"scan: could not tidy confirmed batch {batchId} ({type(e).__name__}).")


scanBatchService = ScanBatchService()
