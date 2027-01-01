"""
scanBatchStore.py

Supabase calls of a photo-to-data batch: the scan_batches, scan_batch_pages and scan_usage tables, their SQL
functions (supabase/migrations/*_create_scan_batches.sql) and the private ScanPages bucket. Services and tasks use
this class, so their tests can swap in a fake; account erasure deletes the rows with its own SQL.

Page photos live at ScanPages/{projectId}/{batchId}-{index}-{uploadId}.jpg: one listing of a project's folder finds
every page, and a name search on the batch id finds one batch's pages.
"""

__all__ = ["BUCKET", "ScanBatchStore", "scanBatchStore"]

from datetime import datetime, timezone

from api.commons import client as sharedClient
from utils import slackAlert
from utils.logger import logger

BUCKET = "ScanPages"
_PAGE = 1000
_BATCH_COLUMNS = "batch_id, project_id, user_id, state, fail_reason, attempts, last_progress_at, created_at, updated_at"
_REVIEW_SWITCH = "scan:review"
_SWEEP = 500  # batches one watchdog or maintenance run handles; the rest wait for the next run


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class ScanBatchStore:
    def __init__(self, client=None):
        self.client = client if client is not None else sharedClient

    # batches
    def create(self, projectId: str, userId: str) -> str:
        rows = self.client.table("scan_batches").insert({"project_id": projectId, "user_id": userId}).execute().data
        return str(rows[0]["batch_id"])

    def get(self, batchId: str, withDraft: bool = False) -> dict | None:
        """The batch row; the draft (up to about 2 MB) only when asked for."""
        columns = f"{_BATCH_COLUMNS}, draft" if withDraft else _BATCH_COLUMNS
        rows = self.client.table("scan_batches").select(columns).eq("batch_id", batchId).limit(1).execute().data
        return rows[0] if rows else None

    def status(self, batchId: str) -> dict | None:
        rows = self.client.rpc("scan_status", {"p_batch": batchId}).execute().data
        return rows[0] if rows else None

    def openBatches(self, projectId: str, userId: str) -> list[dict]:
        return self.client.rpc("scan_open_batches", {"p_project": projectId, "p_user": userId}).execute().data or []

    def start(self, batchId: str, dailyLimit: int) -> str:
        return self.client.rpc("scan_start", {"p_batch": batchId, "p_daily_limit": dailyLimit}).execute().data

    def move(self, batchId: str, fromStates: tuple[str, ...], values: dict) -> bool:
        """Change the batch only while it is in one of `fromStates`; True when this call changed it."""
        # minimal: the changed row (with a draft of up to about 2 MB) is not sent back, only how many rows changed
        response = (self.client.table("scan_batches").update({**values, "updated_at": _now()}, count="exact", returning="minimal")
                    .eq("batch_id", batchId).in_("state", list(fromStates)).execute())
        return bool(response.count)

    def touch(self, batchId: str) -> None:
        now = _now()
        self.client.table("scan_batches").update({"last_progress_at": now, "updated_at": now}).eq("batch_id", batchId).execute()

    def delete(self, batchId: str) -> None:
        self.client.table("scan_batches").delete().eq("batch_id", batchId).execute()

    def inFlightBefore(self, states: tuple[str, ...], cutoff: str) -> list[dict]:
        return (self.client.table("scan_batches").select("batch_id, project_id, state, attempts, confirmed_table_name")
                .in_("state", list(states)).lt("last_progress_at", cutoff).limit(_SWEEP).execute().data or [])

    def createdBefore(self, cutoff: str) -> list[dict]:
        return (self.client.table("scan_batches").select("batch_id, project_id, state")
                .lt("created_at", cutoff).neq("state", "confirming").order("created_at").limit(_SWEEP).execute().data or [])

    def pruneUsage(self, cutoff: str) -> None:
        """Usage older than the daily limit's 24-hour window no longer counts."""
        self.client.table("scan_usage").delete().lt("started_at", cutoff).execute()

    def deleteProject(self, projectId: str) -> None:
        self.client.table("scan_batches").delete().eq("project_id", projectId).execute()

    # pages
    def putPage(self, batchId: str, index: int, path: str) -> tuple[str, str | None]:
        rows = self.client.rpc("scan_put_page", {"p_batch": batchId, "p_index": index, "p_path": path}).execute().data
        return rows[0]["outcome"], rows[0]["replaced_path"]

    def pages(self, batchId: str) -> list[dict]:
        return (self.client.table("scan_batch_pages").select("page_index, storage_path, processed, unread, page_result")
                .eq("batch_id", batchId).order("page_index").execute().data or [])

    def clearPageResults(self, batchId: str) -> None:
        """A confirmed batch's read pages: the table holds them now."""
        self.client.table("scan_batch_pages").update({"page_result": None}).eq("batch_id", batchId).execute()

    def tableSaved(self, projectId: str, tableName: str) -> bool:
        from api.commons import tableFileState
        return tableFileState(self.client, projectId, tableName) is not None

    def savePage(self, batchId: str, index: int, result: dict | None, unread: bool) -> None:
        (self.client.table("scan_batch_pages").update({"page_result": result, "processed": True, "unread": unread})
         .eq("batch_id", batchId).eq("page_index", index).execute())

    # the automatic review: its findings live in each page's result, so they go when that is cleared
    def reviewOn(self) -> bool:
        """Whether scans are reviewed: the Redis key `scan:review` holds "on". Off when Redis does not answer in time."""
        try:
            client = slackAlert._redisClient()  # two-second limits and no retries: `status` and `result` wait for this
            try:
                return client.get(_REVIEW_SWITCH) == b"on"
            finally:
                client.close()
        except Exception as e:
            logger.warning(f"scan: the review switch could not be read, taken as off ({type(e).__name__}).")
            return False

    def reviews(self, batchId: str) -> list[dict]:
        """Each page's {"page_index", "review"} without its rows."""
        return (self.client.table("scan_batch_pages").select("page_index, review:page_result->review")
                .eq("batch_id", batchId).order("page_index").execute().data or [])

    def saveReview(self, batchId: str, index: int, result: dict) -> bool:
        """Store a page's result with its review if the page still waits for one: a job can arrive twice, and the second
        copy must not undo the first. False when the batch has no page results any more (confirmed or discarded)."""
        response = (self.client.table("scan_batch_pages").update({"page_result": result}, count="exact", returning="minimal")
                    .eq("batch_id", batchId).eq("page_index", index).eq("page_result->review->>state", "waiting").execute())
        return bool(response.count) or any(page["review"] for page in self.reviews(batchId))

    # photos
    def uploadPhoto(self, path: str, data: bytes) -> None:
        self.client.storage.from_(BUCKET).upload(path=path, file=data, file_options={"content-type": "image/jpeg"})

    def downloadPhoto(self, path: str) -> bytes:
        return self.client.storage.from_(BUCKET).download(path)

    def removePhotos(self, paths: list[str]) -> None:
        for start in range(0, len(paths), _PAGE):
            self.client.storage.from_(BUCKET).remove(paths[start:start + _PAGE])

    def _list(self, projectId: str, search: str | None = None) -> list[str]:
        bucket = self.client.storage.from_(BUCKET)
        names: list[str] = []
        while True:
            options = {"limit": _PAGE, "offset": len(names), "sortBy": {"column": "name", "order": "asc"}}
            if search:
                options["search"] = search
            page = bucket.list(path=projectId, options=options)
            names.extend(entry.get("name") for entry in page)
            if len(page) < _PAGE:
                return [f"{projectId}/{name}" for name in names if name]

    def batchPhotos(self, projectId: str, batchId: str) -> list[str]:
        return [p for p in self._list(projectId, batchId) if p.split("/", 1)[1].startswith(f"{batchId}-")]

    def projectPhotos(self, projectId: str) -> list[str]:
        return self._list(projectId)

    def removeBatchPhotos(self, projectId: str, batchId: str) -> None:
        self.removePhotos(self.batchPhotos(projectId, batchId))

    def removeProject(self, projectId: str) -> None:
        """Every scan photo and row of a project, for project delete. Photos first: if storage fails, the rows
        stay and the 30-day maintenance removes them later."""
        self.removePhotos(self.projectPhotos(projectId))
        self.deleteProject(projectId)


scanBatchStore = ScanBatchStore()
