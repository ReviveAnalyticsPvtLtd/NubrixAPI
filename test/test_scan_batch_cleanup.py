"""Project delete and account erasure also remove Photo-to-Data batches and page photos."""
from unittest.mock import MagicMock

import pytest

from api.services import managementService as managementModule
from api.services.scanBatchStore import ScanBatchStore
from test.test_user_erasure_repository import FakeConnection


def test_deleting_a_project_removes_its_scan_rows_and_photos(monkeypatch):
    removed = []
    monkeypatch.setattr(managementModule, "removeProjectFiles", lambda client, projectId: None)
    monkeypatch.setattr(managementModule, "importJobs", MagicMock())
    monkeypatch.setattr(ScanBatchStore, "removeProject", lambda self, projectId: removed.append(projectId))
    management = object.__new__(managementModule.ManagementService)
    management.client = MagicMock()
    management.deleteProject("p1")
    assert removed == ["p1"]


def test_a_scan_cleanup_failure_does_not_fail_the_project_delete(monkeypatch):
    monkeypatch.setattr(managementModule, "removeProjectFiles", lambda client, projectId: None)
    monkeypatch.setattr(managementModule, "importJobs", MagicMock())

    def broken(self, projectId):
        raise RuntimeError("storage down")
    monkeypatch.setattr(ScanBatchStore, "removeProject", broken)
    management = object.__new__(managementModule.ManagementService)
    management.client = MagicMock()
    management.deleteProject("p1")


class Bucket:
    def __init__(self, paths=(), missing=False):
        self.paths, self.missing = set(paths), missing

    def list(self, path="", options=None):
        if self.missing:
            raise RuntimeError("{'statusCode': 404, 'error': 'Bucket not found'}")
        prefix = f"{path}/" if path else ""
        names = sorted(p[len(prefix):] for p in self.paths if p.startswith(prefix) and "/" not in p[len(prefix):])
        offset, limit = (options or {}).get("offset", 0), (options or {}).get("limit", 1000)
        return [{"name": n, "id": n, "metadata": {"size": 1}} for n in names[offset:offset + limit]]

    def remove(self, paths):
        self.paths.difference_update(paths)


def cleanupWith(scans):
    from nubrix.triggers.tasks.userErasureTask import UserErasureExternalCleanup
    buckets = {"AnalyticsHub": Bucket(), "userProfileImages": Bucket(), "ScanPages": scans}
    client = type("Client", (), {"storage": type("Storage", (), {"from_": lambda self, name: buckets[name]})()})()
    return UserErasureExternalCleanup(client=client, redisClient=object(), cacheInvalidator=lambda _: None)


def test_erasure_removes_the_projects_scan_photos_and_verifies_them():
    scans = Bucket(["p1/b-0-a.jpg", "p1/b-1-a.jpg", "p9/c-0-a.jpg"])
    cleanup = cleanupWith(scans)
    assert cleanup.deleteStorage("u1", ["p1"])["objectsDeleted"] == 2
    assert scans.paths == {"p9/c-0-a.jpg"}
    scans.paths.add("p1/late-0-a.jpg")
    with pytest.raises(RuntimeError, match="scan page storage remains"):
        cleanup.verifyExternalErasure("u1", ["p1"])


def test_erasure_treats_a_missing_scan_bucket_as_empty():
    assert cleanupWith(Bucket(missing=True))._listScanPaths("p1") == []


def test_erasure_does_not_swallow_other_storage_errors():
    class Broken(Bucket):
        def list(self, path="", options=None):
            raise RuntimeError("gateway timeout")
    with pytest.raises(RuntimeError, match="gateway timeout"):
        cleanupWith(Broken())._listScanPaths("p1")


def test_erasure_deletes_scan_batches_by_project_and_by_user():
    from api.services.userErasureRepository import UserErasureRepository
    connection = FakeConnection()

    class ScanOnly(UserErasureRepository):
        def _tableExists(self, _cursor, tableName):
            return tableName == "scan_batches"

    ScanOnly(connectionFactory=lambda: connection).deleteDatabaseData("r1", "u1", ["p1", "p2"])
    executed = connection.state["executed"]
    assert ("delete from public.scan_batches where project_id = any(%s)", (["p1", "p2"],)) in executed
    assert ('delete from public."scan_batches" where user_id = %s', ("u1",)) in executed


def test_erasure_verification_checks_scan_batches():
    import inspect
    from api.services.userErasureRepository import UserErasureRepository
    assert '("scan_batches", "user_id")' in inspect.getsource(UserErasureRepository.verifyDatabaseErasure)
