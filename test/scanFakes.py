"""An in-memory ScanBatchStore that keeps the SQL functions' rules (test_scan_batch_migration.py checks the SQL)."""
import uuid
from datetime import datetime, timedelta, timezone


def now() -> datetime:
    return datetime.now(timezone.utc)


class FakeStore:
    def __init__(self):
        self.batches: dict[str, dict] = {}
        self.pagesOf: dict[str, dict[int, dict]] = {}
        self.photos: dict[str, bytes] = {}
        self.failRemove = False
        self.usage: list[dict] = []
        self.savedTables: set[tuple[str, str]] = set()
        self.reviewSwitch = False  # off, so every test that leaves it alone shows today's behaviour

    def add(self, projectId="p1", userId="owner-user", state="open", **values) -> str:
        batchId = str(uuid.uuid4())
        stamp = now().isoformat()
        self.batches[batchId] = {
            "batch_id": batchId, "project_id": projectId, "user_id": userId, "state": state, "fail_reason": None,
            "draft": None, "attempts": 0, "last_progress_at": stamp, "created_at": stamp, "updated_at": stamp,
            "processing_started_at": None, "confirmed_table_name": None, **values,
        }
        self.pagesOf[batchId] = {}
        return batchId

    def addPage(self, batchId, index, photo=b"jpeg", **values):
        path = f"{self.batches[batchId]['project_id']}/{batchId}-{index}-x.jpg"
        self.photos[path] = photo
        self.pagesOf[batchId][index] = {"page_index": index, "storage_path": path, "processed": False,
                                       "unread": False, "page_result": None, **values}

    # batches
    def create(self, projectId, userId):
        return self.add(projectId, userId)

    def get(self, batchId, withDraft=False):
        row = self.batches.get(batchId)
        if not row:
            return None
        return dict(row) if withDraft else {k: v for k, v in row.items() if k != "draft"}

    def status(self, batchId):
        row = self.batches.get(batchId)
        if not row:
            return None
        pages = self.pagesOf[batchId].values()
        return {**row, "page_count": len(pages), "pages_processed": sum(1 for p in pages if p["processed"])}

    def openBatches(self, projectId, userId):
        rows = [b for b in self.batches.values() if b["project_id"] == projectId and b["user_id"] == userId
                and b["state"] not in ("confirming", "confirmed")]
        return [{"batch_id": b["batch_id"], "state": b["state"], "page_count": len(self.pagesOf[b["batch_id"]]),
                 "updated_at": b["updated_at"]} for b in sorted(rows, key=lambda b: b["updated_at"], reverse=True)]

    def start(self, batchId, dailyLimit):
        row = self.batches.get(batchId)
        if not row:
            return "missing"
        if row["state"] != "open":
            return row["state"]
        total = len(self.pagesOf[batchId])
        if total == 0:
            return "empty"
        since = now() - timedelta(hours=24)
        today = sum(u["pages"] for u in self.usage if u["user_id"] == row["user_id"] and u["started_at"] >= since)
        if today + total > dailyLimit:
            return "limit"
        self.usage.append({"user_id": row["user_id"], "pages": total, "started_at": now()})
        stamp = now().isoformat()
        row.update(state="queued", processing_started_at=stamp, last_progress_at=stamp, updated_at=stamp,
                   attempts=row["attempts"] + 1)
        return "started"

    def move(self, batchId, fromStates, values):
        row = self.batches.get(batchId)
        if not row or row["state"] not in fromStates:
            return False
        row.update(values, updated_at=now().isoformat())
        return True

    def touch(self, batchId):
        if batchId in self.batches:
            self.batches[batchId]["last_progress_at"] = now().isoformat()

    def delete(self, batchId):
        self.batches.pop(batchId, None)
        self.pagesOf.pop(batchId, None)

    def inFlightBefore(self, states, cutoff):
        return [dict(b) for b in self.batches.values() if b["state"] in states and b["last_progress_at"] < cutoff]

    def createdBefore(self, cutoff):
        return [dict(b) for b in self.batches.values() if b["created_at"] < cutoff and b["state"] != "confirming"]

    def pruneUsage(self, cutoff):
        self.usage = [u for u in self.usage if u["started_at"].isoformat() >= cutoff]

    def deleteProject(self, projectId):
        for batchId in [b for b, row in self.batches.items() if row["project_id"] == projectId]:
            self.delete(batchId)

    # pages
    def putPage(self, batchId, index, path):
        row = self.batches.get(batchId)
        if not row:
            return "missing", None
        if row["state"] in ("confirming", "confirmed"):
            return "confirmed", None
        if row["state"] != "open":
            return "closed", None
        previous = self.pagesOf[batchId].get(index)
        self.pagesOf[batchId][index] = {"page_index": index, "storage_path": path, "processed": False,
                                       "unread": False, "page_result": None}
        row["updated_at"] = now().isoformat()
        return "ok", previous["storage_path"] if previous else None

    def clearPageResults(self, batchId):
        for page in self.pagesOf.get(batchId, {}).values():
            page["page_result"] = None

    def tableSaved(self, projectId, tableName):
        return (projectId, tableName) in self.savedTables

    def pages(self, batchId):
        return [dict(p) for _, p in sorted(self.pagesOf.get(batchId, {}).items())]

    def savePage(self, batchId, index, result, unread):
        page = self.pagesOf.get(batchId, {}).get(index)
        if page is not None:
            page.update(page_result=result, processed=True, unread=unread)

    # the automatic review
    def reviewOn(self):
        return self.reviewSwitch

    def reviews(self, batchId):
        return [{"page_index": p["page_index"], "review": (p["page_result"] or {}).get("review")} for p in self.pages(batchId)]

    def saveReview(self, batchId, index, result):
        page = self.pagesOf.get(batchId, {}).get(index)
        if page and (page["page_result"] or {}).get("review", {}).get("state") == "waiting":
            page["page_result"] = result
        return any(p["review"] for p in self.reviews(batchId))

    # photos
    def uploadPhoto(self, path, data):
        self.photos[path] = data

    def downloadPhoto(self, path):
        return self.photos[path]

    def removePhotos(self, paths):
        if self.failRemove:
            raise RuntimeError("storage down")
        for path in paths:
            self.photos.pop(path, None)

    def batchPhotos(self, projectId, batchId):
        return [p for p in self.photos if p.startswith(f"{projectId}/{batchId}-")]

    def projectPhotos(self, projectId):
        return [p for p in self.photos if p.startswith(f"{projectId}/")]

    def removeBatchPhotos(self, projectId, batchId):
        self.removePhotos(self.batchPhotos(projectId, batchId))

    def removeProject(self, projectId):
        self.removePhotos(self.projectPhotos(projectId))
        self.deleteProject(projectId)
