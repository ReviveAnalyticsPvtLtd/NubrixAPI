"""Blend routes leave the event loop free while they talk to storage, and blend writes never lose one another."""

import asyncio
import copy
import json
import threading
import time
from types import SimpleNamespace

import pytest

from api.routers import blends
from api.services import blendService as blendModule
from utils.dashboardLock import DashboardBusyError
from utils.projectStorage import StorageObjectNotFound

ROUTES = {
    "createDataBlend": lambda user: blends.createDataBlend(SimpleNamespace(projectId="p1"), user=user),
    "deleteDataBlend": lambda user: blends.deleteDataBlend(SimpleNamespace(projectId="p1"), user=user),
    "getDataSources": lambda user: blends.getDataSources("p1", user=user),
    "getFieldsFromSources": lambda user: blends.getFieldsFromSources(SimpleNamespace(projectId="p1"), user=user),
}


@pytest.mark.parametrize("name", ROUTES)
def test_otherRequestsRunWhileABlendRouteWaitsForStorage(monkeypatch, name):
    waiting, otherRequestRan = threading.Event(), threading.Event()
    ranMeanwhile = []

    def slowStorage(**_details):
        waiting.set()
        ranMeanwhile.append(otherRequestRan.wait(2))
        return {}

    monkeypatch.setattr(blends, "requireProjectOwner", lambda *_args: None)
    monkeypatch.setattr(blends.blendService, name, slowStorage)

    async def otherRequest():
        while not waiting.is_set():
            await asyncio.sleep(0.01)
        otherRequestRan.set()

    async def both():
        await asyncio.gather(ROUTES[name](object()), otherRequest())

    asyncio.run(both())

    assert ranMeanwhile == [True]


@pytest.fixture
def files(monkeypatch):
    """blendConfig.json in memory, with a read slow enough that unlocked writers would all start from the same file."""
    stored = {"blendConfig.json": {"old": {"tables": ["a"]}}}

    class Bucket:
        def list(self, path=None, options=None):
            return [{"name": name} for name in stored]

        def upload(self, path, file, file_options=None):
            stored[path.split("/", 1)[1]] = json.loads(file)

    def read(_projectId, name):
        if name not in stored:
            raise StorageObjectNotFound(name)
        content = copy.deepcopy(stored[name])
        time.sleep(0.05)
        return content

    monkeypatch.setattr(blendModule, "readJson", read)
    monkeypatch.setattr(blendModule, "updateProjectModifiedAt", lambda *_args: None)
    monkeypatch.setattr(blendModule.blendService, "client", SimpleNamespace(storage=SimpleNamespace(from_=lambda _bucket: Bucket())))
    return stored


def _create(name):
    blendModule.blendService.createDataBlend(
        SimpleNamespace(projectId="p1", blendName=name, tables=["a", "b"], blendOn=["id"], joinTypes=["inner"]))


def _delete(name):
    blendModule.blendService.deleteDataBlend(SimpleNamespace(projectId="p1", blendName=name))


def test_blendsSavedAndDeletedAtTheSameTimeAreAllKept(files):
    writers = [threading.Thread(target=_create, args=(f"new{n}",)) for n in range(4)] + [threading.Thread(target=_delete, args=("old",))]
    for writer in writers:
        writer.start()
    for writer in writers:
        writer.join(10)

    assert set(files["blendConfig.json"]) == {"new0", "new1", "new2", "new3"}


@pytest.mark.parametrize("write", [_create, _delete])
def test_aBlendWriteThatCannotTakeTheLockSaysSoAndWritesNothing(files, monkeypatch, write):
    from utils.dashboardLock import blendConfigLock
    monkeypatch.setattr("utils.dashboardLock.WAIT_SECONDS", 0.1)

    with blendConfigLock("p1"), pytest.raises(DashboardBusyError) as failure:
        write("old")

    assert failure.value.statusCode == 503
    assert "blend" in failure.value.uiMessage.lower()
    assert files["blendConfig.json"] == {"old": {"tables": ["a"]}}
