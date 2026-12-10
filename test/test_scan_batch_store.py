"""The real ScanBatchStore against a minimal Supabase client: paging, the batch filter, compare-and-set, delete order."""
from api.services.scanBatchStore import BUCKET, ScanBatchStore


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
    def __init__(self, log, table, data):
        self.log, self.table, self.data = log, table, data

    def __getattr__(self, name):
        def step(*args, **kwargs):
            self.log.append((self.table, name, args))
            return self
        return step

    def execute(self):
        return type("Result", (), {"data": self.data})()


class Client:
    def __init__(self, bucket, data=None):
        self.bucket, self.data, self.log = bucket, data, []
        self.storage = type("Storage", (), {"from_": lambda _, name: bucket if name == BUCKET else None})()

    def table(self, name):
        self.log.append((name, "table", ()))
        return Query(self.log, name, self.data)


def test_a_project_listing_pages_through_every_photo():
    names = [f"b-{i:04d}-x.jpg" for i in range(2500)]
    assert len(ScanBatchStore(Client(Bucket(names))).projectPhotos("p1")) == 2500


def test_a_batch_listing_keeps_only_that_batch():
    bucket = Bucket(["b1-0-x.jpg", "b1-1-x.jpg", "b10-0-x.jpg", "c-b1-0-x.jpg"])
    assert ScanBatchStore(Client(bucket)).batchPhotos("p1", "b1") == ["p1/b1-0-x.jpg", "p1/b1-1-x.jpg"]


def test_a_move_that_changed_no_row_reports_false():
    assert ScanBatchStore(Client(Bucket([]), data=[])).move("b1", ("ready",), {"state": "confirming"}) is False
    assert ScanBatchStore(Client(Bucket([]), data=[{"batch_id": "b1"}])).move("b1", ("ready",), {"state": "x"}) is True


def test_project_photos_go_before_rows_and_a_storage_failure_keeps_the_rows():
    import pytest
    failing = Client(Bucket(["b-0-x.jpg"], failRemove=True))
    with pytest.raises(RuntimeError):
        ScanBatchStore(failing).removeProject("p1")
    assert not any(step == "delete" for _, step, _ in failing.log)

    working = Client(Bucket(["b-0-x.jpg"]))
    ScanBatchStore(working).removeProject("p1")
    assert working.bucket.removed == ["p1/b-0-x.jpg"]
    assert ("scan_batches", "delete", ()) in working.log
