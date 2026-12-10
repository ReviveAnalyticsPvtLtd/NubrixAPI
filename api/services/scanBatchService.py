"""
scanBatchService.py

What the photo-to-data routes do (handoff rev 2, §4 and §6). Synchronous: the routes run these with
asyncio.to_thread. Every refusal is a CustomException carrying the errorCode the mobile client matches.
"""

__all__ = ["ScanBatchService", "scanBatchService", "MAX_PAGE_BYTES"]

import uuid
from datetime import datetime, timezone

import fitz
from fastapi import HTTPException

from api.commons import requireProjectOwner, updateProjectModifiedAt
from api.services.scanBatchStore import scanBatchStore
from api.services.scanDrafts import ConfirmRefused, confirmFrame, validateConfirm
from utils.exceptionHandler import CustomException
from utils.logger import logger

MAX_PAGE_BYTES = 3 * 1024 * 1024
UNKNOWN_BATCH = "Unknown batch."
UNKNOWN_PROJECT = "Unknown project."
ALREADY_CONFIRMED = "This batch is already confirmed."
STILL_PROCESSING = "Still reading the pages."
UPLOADS_CLOSED = "This batch is already being read."
DEGENERATE = "We couldn't clearly read this batch. Try rescanning the pages."
NAME_EXISTS = "A table with this name already exists in the project."
_ETA_AFTER_PAGES = 3


def _refuse(status: int, code: str, message: str, detail: str | None = None) -> CustomException:
    return CustomException(ValueError(detail or message), statusCode=status, uiMessage=message, errorCode=code)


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

    def _ownBatch(self, batchId: str, user) -> dict:
        row = self.store.get(batchId) if _isUuid(batchId) else None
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
            raise _refuse(400, "BAD_REQUEST", "This page photo is too large. Please retake it.")
        if not self._isImage(data):
            raise _refuse(400, "BAD_REQUEST", "This page photo could not be read. Please retake it.")
        row = self._ownBatch(batchId, user)
        if row["state"] != "open":
            raise _refuse(409, "UPLOADS_CLOSED", UPLOADS_CLOSED)
        path = f"{row['project_id']}/{batchId}-{pageIndex}-{uuid.uuid4().hex}.jpg"
        self.store.uploadPhoto(path, data)
        outcome, replaced = self.store.putPage(batchId, pageIndex, path)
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
        if not data.startswith(b"\xff\xd8\xff"):
            return False
        try:
            return fitz.Pixmap(data).width > 0
        except Exception:
            return False

    # §4.3
    def startProcessing(self, batchId: str, user, enqueue) -> dict:
        self._ownBatch(batchId, user)
        outcome = self.store.start(batchId, self.settings["dailyPageLimit"])
        if outcome == "started":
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

    # §4.4: one status read and the owner check, nothing written
    def getStatus(self, batchId: str, user) -> dict:
        row = self.store.status(batchId) if _isUuid(batchId) else None
        if row is None:
            raise _refuse(404, "NOT_FOUND", UNKNOWN_BATCH)
        self._ownProject(row["project_id"], user, UNKNOWN_BATCH)
        state = "ready" if row["state"] in ("confirming", "confirmed") else row["state"]
        answer = {"batchId": batchId, "state": state,
                  "pagesProcessed": int(row["pages_processed"]), "pageCount": int(row["page_count"])}
        if state == "failed":
            answer["reason"] = row.get("fail_reason") or DEGENERATE
        eta = self._eta(row)
        if state in ("queued", "processing") and eta is not None:
            answer["etaSeconds"] = eta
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
        row = self._ownBatch(batchId, user)
        state, draft = row["state"], row.get("draft")
        if state in ("confirming", "confirmed"):
            raise _refuse(409, "ALREADY_CONFIRMED", ALREADY_CONFIRMED)
        if state == "failed" or (state == "ready" and not draft):
            raise _refuse(422, "DEGENERATE_RESULT", DEGENERATE)
        if state != "ready":
            raise _refuse(409, "STILL_PROCESSING", STILL_PROCESSING)
        return {"batchId": batchId, **draft}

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
            self.store.delete(batchId)
            self._removeBatchPhotosQuietly(row["project_id"], batchId)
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
        if not self.store.move(batchId, ("ready",), {"state": "confirming", "last_progress_at": datetime.now(timezone.utc).isoformat()}):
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
            self.store.move(batchId, ("confirming",), {"state": "ready"})
            raise
        updateProjectModifiedAt(projectId)
        try:
            from api.services.managementService import managementService
            managementService.generateMetadataForTables(projectId=projectId, tableNames=[tableName], userId=user.userId)
        except Exception as e:
            dataLoadService._logMetadataFailure("scan", [tableName], e)
        self.store.move(batchId, ("confirming",), {"state": "confirmed", "confirmed_table_name": tableName, "draft": None})
        try:
            enqueueKpis(projectId, user.userId)
        except Exception as e:
            logger.error(f"scan: KPI generation for project {projectId} could not be queued ({type(e).__name__}).")
        self._removeBatchPhotosQuietly(projectId, batchId)
        return {"tableName": tableName}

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

    # photos are cleaned up best-effort; the daily maintenance collects what is left
    def _removeQuietly(self, paths: list[str]) -> None:
        try:
            self.store.removePhotos(paths)
        except Exception as e:
            logger.warning(f"scan: could not remove {len(paths)} page photo(s) ({type(e).__name__}).")

    def _removeBatchPhotosQuietly(self, projectId: str, batchId: str) -> None:
        try:
            self.store.removeBatchPhotos(projectId, batchId)
        except Exception as e:
            logger.warning(f"scan: could not remove the photos of batch {batchId} ({type(e).__name__}).")


scanBatchService = ScanBatchService()
