"""The real ScanBatchStore against a minimal Supabase client: paging, the batch filter, compare-and-set, delete order."""
import httpx
import pytest
from postgrest import SyncPostgrestClient

from api.services.scanBatchStore import BUCKET, ScanBatchStore
from utils import slackAlert


class Bucket:
    def __init__(self, names, failRemove=False):
        self.names, self.failRemove, self.removed = sorted(names), failRemove, []

    def list(self, path, options):
        names = [n for n in self.names if not options.get("search") or options["search"] in n]
        return [{"name": n} for n in names[options["offset"]:options["offset"] + options["limit"]]]

    def remove(self, paths):
        if self.failRemove:
            raise RuntimeError("storage down")
        self.removed.extend(paths)


class Query:
    def __init__(self, log, table, data, count):
        self.log, self.table, self.data, self.count = log, table, data, count

    def __getattr__(self, name):
        def step(*args, **kwargs):
            self.log.append((self.table, name, args, kwargs))
            return self
        return step

    def execute(self):
        return type("Result", (), {"data": self.data, "count": self.count})()


class Client:
    def __init__(self, bucket, data=None, count=None):
        self.bucket, self.data, self.count, self.log = bucket, data, count, []
        self.storage = type("Storage", (), {"from_": lambda _, name: bucket if name == BUCKET else None})()

    def table(self, name):
        self.log.append((name, "table", (), {}))
        return Query(self.log, name, self.data, self.count)


def test_a_project_listing_pages_through_every_photo():
    names = [f"b-{i:04d}-x.jpg" for i in range(2500)]
    assert len(ScanBatchStore(Client(Bucket(names))).projectPhotos("p1")) == 2500


def test_a_batch_listing_keeps_only_that_batch():
    bucket = Bucket(["b1-0-x.jpg", "b1-1-x.jpg", "b10-0-x.jpg", "c-b1-0-x.jpg"])
    assert ScanBatchStore(Client(bucket)).batchPhotos("p1", "b1") == ["p1/b1-0-x.jpg", "p1/b1-1-x.jpg"]


def test_a_move_reports_whether_it_changed_a_row_without_sending_the_row_back():
    assert ScanBatchStore(Client(Bucket([]), count=0)).move("b1", ("ready",), {"state": "confirming"}) is False
    client = Client(Bucket([]), count=1)
    assert ScanBatchStore(client).move("b1", ("ready",), {"state": "x"}) is True
    update = next(step for step in client.log if step[1] == "update")
    assert (update[3]["returning"], update[3]["count"]) == ("minimal", "exact")


def test_a_batch_read_leaves_the_draft_out_unless_asked():
    client = Client(Bucket([]), data=[{"batch_id": "b1"}])
    store = ScanBatchStore(client)
    store.get("b1")
    store.get("b1", withDraft=True)
    selects = [step[2][0] for step in client.log if step[1] == "select"]
    assert "draft" not in selects[0] and selects[1].endswith(", draft")


def test_project_photos_go_before_rows_and_a_storage_failure_keeps_the_rows():
    import pytest
    failing = Client(Bucket(["b-0-x.jpg"], failRemove=True))
    with pytest.raises(RuntimeError):
        ScanBatchStore(failing).removeProject("p1")
    assert not any(step[1] == "delete" for step in failing.log)

    working = Client(Bucket(["b-0-x.jpg"]))
    ScanBatchStore(working).removeProject("p1")
    assert working.bucket.removed == ["p1/b-0-x.jpg"]
    assert ("scan_batches", "delete", (), {}) in working.log


def storeOver(changed=0, rows=()):
    """The store on the real query builder, its requests kept instead of sent; a read answers `rows`."""
    requests = []

    def answer(request):
        requests.append(request)
        return httpx.Response(200, json=list(rows), headers={"content-range": f"*/{changed}"})

    return ScanBatchStore(SyncPostgrestClient("http://db.test", http_client=httpx.Client(transport=httpx.MockTransport(answer)))), requests


@pytest.mark.parametrize("changed,reviews,batchLeft", [
    (1, [], True), (0, [None, {"state": "done", "findings": []}], True),  # another copy of the job was first
    (0, [None, None], False), (0, [], False)])  # confirmed, discarded
def test_a_review_is_stored_only_while_the_page_waits_for_one(changed, reviews, batchLeft):
    store, requests = storeOver(changed, [{"page_index": i, "review": r} for i, r in enumerate(reviews)])
    assert store.saveReview("b1", 3, {"rows": []}) is batchLeft
    request = requests[0]
    assert (request.method, dict(request.url.params)) == (
        "PATCH", {"batch_id": "eq.b1", "page_index": "eq.3", "page_result->review->>state": "eq.waiting"})
    assert request.headers["prefer"] == "return=minimal,count=exact"


def test_reviews_are_read_without_the_rows():
    store, requests = storeOver()
    assert store.reviews("b1") == []
    assert dict(requests[0].url.params) == {"select": "page_index,review:page_result->review", "batch_id": "eq.b1", "order": "page_index.asc"}


@pytest.mark.parametrize("value,on", [(b"on", True), (b"off", False), (b"1", False), (None, False), (ConnectionError(), False)])
def test_the_switch_is_on_only_for_the_word_on(monkeypatch, value, on):
    class Redis:
        def get(self, key):
            assert key == "scan:review"
            if isinstance(value, Exception):
                raise value
            return value

        def close(self):
            pass

    monkeypatch.setattr(slackAlert, "_redisClient", Redis)
    assert ScanBatchStore(client=object()).reviewOn() is on
