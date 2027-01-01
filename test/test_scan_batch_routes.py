"""The eight Photo-to-Data routes against the contract in the handoff (rev 2, §4 and §7)."""
import uuid
from datetime import timedelta
from unittest.mock import Mock

import fitz
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from loguru import logger

import api.commons as commons
from api.commons import UserContext
from api.routers import scanBatch
from api.services import scanBatchService as serviceModule
from api.services.dataLoadService import dataLoadService
from api.services.scanDrafts import buildDraft, placeholderText
from nubrix.triggers.tasks import scanBatchTask
from test.scanFakes import FakeStore, now
from utils import exceptionHandler
from utils.exceptionHandler import CustomException

OWNER = UserContext(userId="owner-user", email="owner@test.example", token="t")
JPEG = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 4, 4), False).tobytes("jpeg")
DRAFT = {"columns": ["Date", "Credit"], "rows": [["2026-11-03", "250.00"]],
         "provenance": [{"rowIndex": 0, "pageIndex": 0}], "lowConfidenceCells": []}


class Owners:
    """The Projects owner lookup: p1 is the caller's, p2 someone else's."""

    def __init__(self):
        self.projectId = None

    def table(self, _):
        return self

    def select(self, *_):
        return self

    def eq(self, _, value):
        self.projectId = value
        return self

    def limit(self, *_):
        return self

    def execute(self):
        owner = {"p1": OWNER.userId, "p2": "someone-else"}.get(self.projectId)
        return type("R", (), {"data": [{"ownerUserId": owner}] if owner else []})()


@pytest.fixture
def env(monkeypatch):
    for module in (scanBatch, serviceModule, exceptionHandler):
        monkeypatch.setattr(module, "logger", logger, raising=False)
    monkeypatch.setattr(commons, "client", Owners())
    store = FakeStore()
    service = serviceModule.scanBatchService
    monkeypatch.setattr(service, "store", store)
    monkeypatch.setattr(service, "_settings", {"dailyPageLimit": 5})
    sendProcess, sendKpis = Mock(), Mock()
    monkeypatch.setattr(scanBatchTask, "sendProcess", sendProcess)
    monkeypatch.setattr(scanBatchTask, "sendKpis", sendKpis)
    monkeypatch.setattr(scanBatch, "_celeryApp", lambda: "app")
    written = {}
    monkeypatch.setattr(dataLoadService, "_acceptTableName", Mock(return_value=[]))
    monkeypatch.setattr(dataLoadService, "_writeTable", lambda projectId, name, claims, write: written.update({name: write}))
    monkeypatch.setattr(serviceModule, "updateProjectModifiedAt", Mock())
    from api.services.managementService import managementService
    metadata = Mock()
    monkeypatch.setattr(managementService, "generateMetadataForTables", metadata)

    app = FastAPI()
    app.include_router(scanBatch.router, prefix="/loaders/scanBatch")
    for route in scanBatch.router.routes:
        if isinstance(route, APIRoute):
            for dependency in route.dependant.dependencies:
                app.dependency_overrides[dependency.call] = lambda: OWNER

    @app.exception_handler(HTTPException)
    async def flat(_, error):
        return JSONResponse(status_code=error.status_code, content=error.detail)

    return type("Env", (), {"client": TestClient(app), "store": store, "sendProcess": sendProcess,
                            "sendKpis": sendKpis, "written": written, "metadata": metadata})


URL = "/loaders/scanBatch"


def refused(response, status, code):
    body = response.json()
    assert response.status_code == status, body
    assert body["status"] == status and body["errorCode"] == code
    assert body["message"].endswith(".")
    return body


def upload(env, batchId, index=0, data=JPEG):
    return env.client.post(f"{URL}/{batchId}/page", data={"index": str(index)},
                           files={"file": ("page-1.jpg", data, "image/jpeg")} if data is not None else None)


# every route is behind the subscription gate
def test_every_route_needs_an_active_subscription_and_status_a_cached_plan_check():
    for route in scanBatch.router.routes:
        calls = {d.call for d in route.dependant.dependencies}
        gate = commons.requireProductAccess if route.path == "/{batchId}/status" else commons.requireActiveSubscription
        assert gate in calls, route.path


# §4.1
def test_create_opens_a_new_batch_each_time(env):
    first = env.client.post(f"{URL}/p1")
    second = env.client.post(f"{URL}/p1")
    assert first.status_code == 200 and second.status_code == 200
    assert first.json()["batchId"] != second.json()["batchId"]
    assert env.store.batches[first.json()["batchId"]]["state"] == "open"


@pytest.mark.parametrize("project", ["p2", "nope"])
def test_create_in_someone_elses_or_an_unknown_project_is_not_found(env, project):
    body = refused(env.client.post(f"{URL}/{project}"), 404, "NOT_FOUND")
    assert body["message"] == "Unknown project."


# §4.2
def test_a_page_is_stored_and_a_reupload_replaces_it(env):
    batchId = env.store.add()
    first = upload(env, batchId, 4)
    assert first.status_code == 200 and first.json() == {"pageId": f"{batchId}:4", "index": 4}
    oldPath = env.store.pagesOf[batchId][4]["storage_path"]
    assert upload(env, batchId, 4).status_code == 200
    assert len(env.store.pagesOf[batchId]) == 1
    assert oldPath not in env.store.photos
    assert env.store.pagesOf[batchId][4]["storage_path"] in env.store.photos


@pytest.mark.parametrize("index", ["-1", "150", "x", ""])
def test_a_page_index_outside_0_to_149_is_refused(env, index):
    refused(upload(env, env.store.add(), index), 400, "BAD_REQUEST")


PNG = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 4, 4), False).tobytes("png")


@pytest.mark.parametrize("data", [b"not an image", JPEG[:20], JPEG[:-2], JPEG[:-12], PNG, b"", None, JPEG + b"\0" * serviceModule.MAX_PAGE_BYTES],
                         ids=["junk", "truncated", "no-end-marker", "cut-short", "png", "empty", "missing", "oversized"])
def test_a_missing_unreadable_or_oversized_photo_is_refused(env, data):
    refused(upload(env, env.store.add(), 0, data), 400, "BAD_REQUEST")


def test_a_page_after_process_is_refused(env):
    for state in ("queued", "processing", "ready", "failed", "confirmed"):
        refused(upload(env, env.store.add(state=state)), 409, "UPLOADS_CLOSED")


def test_a_page_that_loses_the_race_with_process_leaves_no_photo(env, monkeypatch):
    batchId = env.store.add()
    monkeypatch.setattr(env.store, "putPage", lambda *_: ("closed", None))
    refused(upload(env, batchId), 409, "UPLOADS_CLOSED")
    assert env.store.photos == {}


@pytest.mark.parametrize("batchId", ["not-a-uuid", str(uuid.uuid4())])
def test_a_page_for_an_unknown_batch_is_not_found(env, batchId):
    refused(upload(env, batchId), 404, "NOT_FOUND")


def test_a_batch_in_someone_elses_project_is_not_found(env):
    batchId = env.store.add(projectId="p2")
    body = refused(upload(env, batchId), 404, "NOT_FOUND")
    assert body["message"] == "Unknown batch."


# §4.3
def test_process_starts_reading_once_and_sends_a_queued_batch_again(env):
    batchId = env.store.add()
    env.store.addPage(batchId, 0)
    first = env.client.post(f"{URL}/{batchId}/process")
    again = env.client.post(f"{URL}/{batchId}/process")
    assert (first.status_code, first.json()) == (202, {"state": "queued"})
    assert (again.status_code, again.json()) == (202, {"state": "queued"})
    # sent again, so a retry after a lost message gets it read; the worker's claim reads it once
    assert env.sendProcess.call_count == 2
    assert [u["pages"] for u in env.store.usage] == [1]


def test_process_on_a_batch_being_read_sends_nothing(env):
    batchId = env.store.add(state="processing")
    assert env.client.post(f"{URL}/{batchId}/process").json() == {"state": "processing"}
    env.sendProcess.assert_not_called()


def test_process_with_no_pages_is_refused(env):
    refused(env.client.post(f"{URL}/{env.store.add()}/process"), 400, "BAD_REQUEST")


def test_process_over_the_daily_limit_is_refused_and_the_batch_stays_open(env):
    batchId = env.store.add()
    for index in range(6):
        env.store.addPage(batchId, index)
    body = refused(env.client.post(f"{URL}/{batchId}/process"), 400, "BAD_REQUEST")
    assert "today" in body["message"]
    assert env.store.batches[batchId]["state"] == "open"


def test_process_on_a_confirmed_batch_is_refused(env):
    refused(env.client.post(f"{URL}/{env.store.add(state='confirmed')}/process"), 409, "ALREADY_CONFIRMED")


# §4.4
def test_status_counts_stored_pages(env):
    batchId = env.store.add(state="processing")
    env.store.addPage(batchId, 0, processed=True)
    env.store.addPage(batchId, 1)
    response = env.client.get(f"{URL}/{batchId}/status")
    assert response.json() == {"batchId": batchId, "state": "processing", "pagesProcessed": 1, "pageCount": 2}


def test_status_gives_an_eta_once_a_few_pages_are_read(env):
    batchId = env.store.add(state="processing", processing_started_at=(now() - timedelta(seconds=30)).isoformat())
    for index in range(6):
        env.store.addPage(batchId, index, processed=index < 3)
    assert 25 <= env.client.get(f"{URL}/{batchId}/status").json()["etaSeconds"] <= 35


def test_a_failed_batch_reports_its_reason(env):
    batchId = env.store.add(state="failed", fail_reason="The register was too blurred to read reliably.")
    body = env.client.get(f"{URL}/{batchId}/status").json()
    assert (body["state"], body["reason"]) == ("failed", "The register was too blurred to read reliably.")


def test_status_of_an_unknown_batch_is_not_found(env):
    refused(env.client.get(f"{URL}/{uuid.uuid4()}/status"), 404, "NOT_FOUND")


# §4.5
def test_the_result_is_the_whole_draft(env):
    batchId = env.store.add(state="ready", draft=DRAFT)
    assert env.client.get(f"{URL}/{batchId}/result").json() == {"batchId": batchId, **DRAFT}


@pytest.mark.parametrize("state", ["open", "queued", "processing"])
def test_the_result_before_ready_says_still_processing(env, state):
    refused(env.client.get(f"{URL}/{env.store.add(state=state)}/result"), 409, "STILL_PROCESSING")


def test_an_unusable_draft_or_failed_batch_is_degenerate(env):
    refused(env.client.get(f"{URL}/{env.store.add(state='ready')}/result"), 422, "DEGENERATE_RESULT")
    refused(env.client.get(f"{URL}/{env.store.add(state='failed', fail_reason='x.')}/result"), 422, "DEGENERATE_RESULT")


# §4.6
def test_the_open_list_shows_the_callers_unconfirmed_batches(env):
    shown = env.store.add(state="ready")
    env.store.addPage(shown, 0)
    env.store.add(state="confirmed")
    env.store.add(userId="someone-else")
    body = env.client.get(f"{URL}/open/p1").json()
    assert [(b["batchId"], b["state"], b["pageCount"]) for b in body["batches"]] == [(shown, "ready", 1)]
    assert body["batches"][0]["updatedAt"].endswith("Z")


def test_the_open_list_of_someone_elses_project_is_not_found(env):
    refused(env.client.get(f"{URL}/open/p2"), 404, "NOT_FOUND")


# §4.7
def test_discard_removes_the_batch_and_its_photos(env):
    batchId = env.store.add()
    env.store.addPage(batchId, 0)
    assert env.client.delete(f"{URL}/{batchId}").json() == {"removed": True}
    assert batchId not in env.store.batches and env.store.photos == {}


@pytest.mark.parametrize("batchId", ["not-a-uuid", str(uuid.uuid4())])
def test_discarding_a_missing_batch_succeeds(env, batchId):
    response = env.client.delete(f"{URL}/{batchId}")
    assert (response.status_code, response.json()) == (200, {"removed": True})


def test_discarding_a_confirmed_batch_keeps_it(env):
    batchId = env.store.add(state="confirmed")
    assert env.client.delete(f"{URL}/{batchId}").json() == {"removed": True}
    assert batchId in env.store.batches


# §4.8
BODY = {"tableName": "Ledger register Nov 2026", "columns": ["Date", "Credit"],
        "rows": [["2026-11-03", "250.00"], [placeholderText(1), ""]]}


def test_confirm_stores_the_table_and_queues_kpis(env):
    batchId = env.store.add(state="ready", draft=DRAFT)
    env.store.addPage(batchId, 0)
    response = env.client.post(f"{URL}/{batchId}/confirm", json=BODY)
    assert (response.status_code, response.json()) == (201, {"tableName": "Ledger_register_Nov_2026"})
    row = env.store.batches[batchId]
    assert (row["state"], row["confirmed_table_name"], row["draft"]) == ("confirmed", "Ledger_register_Nov_2026", None)
    assert "Ledger_register_Nov_2026" in env.written
    env.metadata.assert_called_once()
    env.sendKpis.assert_called_once_with("app", "p1", OWNER.userId)
    assert env.store.photos == {}
    assert env.store.pagesOf[batchId][0]["page_result"] is None


def test_a_second_confirm_is_already_confirmed(env):
    batchId = env.store.add(state="ready", draft=DRAFT)
    assert env.client.post(f"{URL}/{batchId}/confirm", json=BODY).status_code == 201
    refused(env.client.post(f"{URL}/{batchId}/confirm", json=BODY), 409, "ALREADY_CONFIRMED")


def test_a_confirm_while_another_is_saving_is_already_confirmed(env):
    refused(env.client.post(f"{URL}/{env.store.add(state='confirming')}/confirm", json=BODY), 409, "ALREADY_CONFIRMED")


def test_a_taken_name_asks_again_and_leaves_the_batch_ready(env, monkeypatch):
    taken = CustomException(ValueError("taken"), statusCode=409, uiMessage="A table named 'x' already exists.")
    monkeypatch.setattr(dataLoadService, "_acceptTableName", Mock(side_effect=taken))
    batchId = env.store.add(state="ready", draft=DRAFT)
    body = refused(env.client.post(f"{URL}/{batchId}/confirm", json=BODY), 409, "TABLE_NAME_EXISTS")
    assert body["message"] == serviceModule.NAME_EXISTS
    assert env.store.batches[batchId]["state"] == "ready"


def test_a_failed_write_leaves_the_batch_ready(env, monkeypatch):
    def broken(*_):
        raise CustomException(RuntimeError("upload failed"), statusCode=500)
    monkeypatch.setattr(dataLoadService, "_writeTable", broken)
    batchId = env.store.add(state="ready", draft=DRAFT)
    assert env.client.post(f"{URL}/{batchId}/confirm", json=BODY).status_code == 500
    assert (env.store.batches[batchId]["state"], env.store.batches[batchId]["confirmed_table_name"]) == ("ready", None)


def test_a_failed_metadata_step_still_confirms(env):
    env.metadata.side_effect = RuntimeError("sandbox busy")
    batchId = env.store.add(state="ready", draft=DRAFT)
    assert env.client.post(f"{URL}/{batchId}/confirm", json=BODY).status_code == 201


@pytest.mark.parametrize("body", [
    {**BODY, "tableName": ""}, {**BODY, "tableName": "!!!"}, {**BODY, "rows": []},
    {**BODY, "columns": ["A", "a"]}, {**BODY, "rows": [["only"]]}, {**BODY, "rows": [[placeholderText(0), ""]]},
])
def test_an_invalid_payload_is_a_bad_request(env, body):
    batchId = env.store.add(state="ready", draft=DRAFT)
    refused(env.client.post(f"{URL}/{batchId}/confirm", json=body), 400, "BAD_REQUEST")
    assert env.store.batches[batchId]["state"] == "ready"


def test_a_body_that_is_not_json_or_too_large_is_a_bad_request(env):
    batchId = env.store.add(state="ready", draft=DRAFT)
    refused(env.client.post(f"{URL}/{batchId}/confirm", content=b"{nope"), 400, "BAD_REQUEST")
    refused(env.client.post(f"{URL}/{batchId}/confirm", content=b" " * (scanBatch.MAX_CONFIRM_BYTES + 1)), 400, "BAD_REQUEST")


@pytest.mark.parametrize("state,status,code", [
    ("processing", 409, "STILL_PROCESSING"), ("open", 409, "STILL_PROCESSING"), ("failed", 422, "DEGENERATE_RESULT"),
])
def test_confirm_before_ready_is_refused(env, state, status, code):
    extra = {"fail_reason": "x."} if state == "failed" else {}
    refused(env.client.post(f"{URL}/{env.store.add(state=state, **extra)}/confirm", json=BODY), status, code)


def test_confirm_of_an_unknown_batch_is_not_found(env):
    refused(env.client.post(f"{URL}/{uuid.uuid4()}/confirm", json=BODY), 404, "NOT_FOUND")


def test_the_open_list_route_is_matched_before_the_batch_routes():
    paths = [route.path for route in scanBatch.router.routes]
    assert paths.index("/open/{projectId}") < paths.index("/{batchId}/result")


def test_a_database_outage_answers_a_flat_503(env, monkeypatch):
    def down(*_):
        raise RuntimeError("postgrest: relation does not exist")
    monkeypatch.setattr(env.store, "status", down)
    response = env.client.get(f"{URL}/{env.store.add()}/status")
    assert response.status_code == 503
    assert response.json() == {"status": 503, "message": scanBatch.UNAVAILABLE}


# review round: ownership on every batch route
@pytest.mark.parametrize("method, suffix", [("get", "status"), ("get", "result"), ("post", "process"),
                                            ("delete", ""), ("post", "confirm")])
def test_another_users_batch_is_unknown_and_left_alone(env, method, suffix):
    batchId = env.store.add(projectId="p2", userId="someone-else", state="ready", draft=DRAFT)
    env.store.addPage(batchId, 0)
    url = f"{URL}/{batchId}/{suffix}".rstrip("/")
    response = getattr(env.client, method)(url, **({"json": BODY} if suffix == "confirm" else {}))
    refused(response, 404, "NOT_FOUND")
    assert env.store.batches[batchId]["state"] == "ready" and env.store.photos
    assert env.written == {}


@pytest.mark.parametrize("state", ["confirming", "confirmed"])
def test_a_saved_batch_shows_as_ready_and_has_no_result(env, state):
    batchId = env.store.add(state=state)
    assert env.client.get(f"{URL}/{batchId}/status").json()["state"] == "ready"
    refused(env.client.get(f"{URL}/{batchId}/result"), 409, "ALREADY_CONFIRMED")


def test_a_photo_too_large_to_decode_safely_is_refused(env):
    batchId = env.store.add()
    wide = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, serviceModule.MAX_PAGE_SIDE + 1, 8), False).tobytes("jpeg")
    refused(upload(env, batchId, data=wide), 400, "BAD_REQUEST")
    assert env.store.photos == {}


def test_an_upload_the_database_drops_leaves_no_photo(env, monkeypatch):
    batchId = env.store.add()

    def down(*_):
        raise RuntimeError("rpc timeout")
    monkeypatch.setattr(env.store, "putPage", down)
    assert upload(env, batchId).status_code == 503
    assert env.store.photos == {}


def test_a_discard_storage_refuses_keeps_the_batch_to_retry(env):
    batchId = env.store.add()
    env.store.addPage(batchId, 0)
    env.store.failRemove = True
    assert env.client.delete(f"{URL}/{batchId}").status_code == 503
    assert batchId in env.store.batches and env.store.photos
    env.store.failRemove = False
    assert env.client.delete(f"{URL}/{batchId}").json() == {"removed": True}
    assert batchId not in env.store.batches and env.store.photos == {}


def test_discarding_a_read_batch_does_not_give_back_its_pages(env):
    first = env.store.add()
    for index in range(3):
        env.store.addPage(first, index)
    assert env.client.post(f"{URL}/{first}/process").status_code == 202
    env.client.delete(f"{URL}/{first}")
    second = env.store.add()
    for index in range(3):
        env.store.addPage(second, index)
    refused(env.client.post(f"{URL}/{second}/process"), 400, "BAD_REQUEST")


def test_confirm_writes_the_reviewed_rows(env, tmp_path):
    import pandas as pd
    batchId = env.store.add(state="ready", draft=DRAFT)
    body = {"tableName": "Ledger", "columns": ["Date", "Credit", "Note"],
            "rows": [["2026-11-03", "₹1,250.50", "—"], [placeholderText(1), "", ""], ["2026-11-04", "-", "late"]]}
    assert env.client.post(f"{URL}/{batchId}/confirm", json=body).status_code == 201
    env.written["Ledger"](str(tmp_path / "t.parquet"))
    frame = pd.read_parquet(tmp_path / "t.parquet")
    assert list(frame.columns) == ["Date", "Credit", "Note"] and len(frame) == 2
    assert frame["Credit"].tolist()[0] == 1250.5 and pd.isna(frame["Credit"].tolist()[1])
    assert pd.isna(frame["Note"].tolist()[0]) and frame["Note"].tolist()[1] == "late"


def test_a_saved_table_is_never_answered_as_an_error(env, monkeypatch):
    batchId = env.store.add(state="ready", draft=DRAFT)
    monkeypatch.setattr(serviceModule, "updateProjectModifiedAt", Mock(side_effect=RuntimeError("db blip")))
    monkeypatch.setattr(serviceModule.time, "sleep", lambda _: None)
    moves = env.store.move

    def flaky(batch, fromStates, values):
        if values.get("state") == "confirmed":
            raise RuntimeError("db blip")
        return moves(batch, fromStates, values)
    monkeypatch.setattr(env.store, "move", flaky)
    response = env.client.post(f"{URL}/{batchId}/confirm", json=BODY)
    assert (response.status_code, response.json()) == (201, {"tableName": "Ledger_register_Nov_2026"})
    assert "Ledger_register_Nov_2026" in env.written


# second review round
def test_an_upload_body_far_over_the_cap_is_refused_unread(env):
    batchId = env.store.add()
    response = upload(env, batchId, 0, JPEG + b"\0" * (serviceModule.MAX_PAGE_BYTES + 128 * 1024))
    refused(response, 400, "BAD_REQUEST")
    assert response.json()["message"] == serviceModule.PHOTO_TOO_LARGE
    assert env.store.photos == {} and env.store.pagesOf[batchId] == {}


def test_a_failed_owner_lookup_keeps_its_own_503(env, monkeypatch):
    class Down(Owners):
        def execute(self):
            raise RuntimeError("postgrest down")
    monkeypatch.setattr(commons, "client", Down())
    batchId = env.store.add(state="ready", draft=DRAFT)
    refused(env.client.get(f"{URL}/{batchId}/result"), 503, "PROJECT_ACCESS_UNAVAILABLE")


def test_status_of_the_callers_batch_needs_no_project_lookup(env, monkeypatch):
    class Down(Owners):
        def execute(self):
            raise AssertionError("status looked the project up")
    monkeypatch.setattr(commons, "client", Down())
    assert env.client.get(f"{URL}/{env.store.add()}/status").status_code == 200


def test_an_oversized_body_is_read_to_its_end_so_the_phone_gets_the_answer():
    import asyncio
    from api.routers import scanBatch as routes
    sent = []

    class Streaming:
        async def stream(self):
            for _ in range(10):
                sent.append(1)
                yield b"x" * 1000

    assert asyncio.run(routes.cappedBody(Streaming(), 2500)) is None
    assert len(sent) == 10  # not cut off at the third chunk: a client still sending would see its connection reset


# the automatic review, as the app sees it
REGISTER = ["Date", "Item", "Qty", "Rate", "Amount"]
PAGES = [  # the worked example of the design: page 2 is blurred
    {"rows": [["03/11/26", "Rice", "2", "210", "420"], ["03/11/26", "Tea", "1", "40", "70/-"], ["04/11/26", "Sugar", "1", "1.000", "1.000"]],
     "doubtful": [[2, 3], [2, 4]],
     "review": {"state": "done", "findings": [{"row": 1, "col": 4, "problem": "does_not_add_up", "seen": "", "reason": "1 x 40 is 40, not 70/-"}]}},
    {"rows": [["14/13/26", "Soap", "3", "30", "90"]], "doubtful": [[0, c] for c in range(5)], "review": {"state": "blurred"}},
    {"rows": [["15/11/26", "Dal", "2", "120", "240"]] * 2, "doubtful": [],
     "review": {"state": "done", "findings": [
         {"row": 1, "col": None, "problem": "repeated_row", "seen": "the same twice", "reason": "Row 2 repeats row 1 exactly"}]}},
]
WAITING = {"state": "waiting"}


def scanned(env, pages=PAGES, on=True, **values):
    """A ready batch made of these page results, with the review's switch on or off."""
    env.store.reviewSwitch = on
    draft = buildDraft(REGISTER, [{"index": i, **page} for i, page in enumerate(pages)]).draft
    batchId = env.store.add(state="ready", **{"draft": draft, **values})
    for index, page in enumerate(pages):
        env.store.addPage(batchId, index, processed=True, page_result=dict(page))
    return batchId


def withReviews(*reviews):
    return [{**PAGES[2], "review": review} for review in reviews]


def ask(env, batchId, what):
    response = env.client.get(f"{URL}/{batchId}/{what}")
    assert response.status_code == 200, response.json()
    return response.json()


def test_the_result_carries_the_review(env):
    batchId = scanned(env)
    assert ask(env, batchId, "result") == {
        "batchId": batchId,
        "columns": REGISTER,
        "rows": [row for page in PAGES for row in page["rows"]],
        "provenance": [{"rowIndex": r, "pageIndex": p} for r, p in enumerate([0, 0, 0, 1, 2, 2])],
        "lowConfidenceCells": [{"rowIndex": r, "colIndex": c} for r, c in [(2, 3), (2, 4), (3, 0), (3, 1), (3, 2), (3, 3), (3, 4)]],
        "review": {
            "state": "done",
            "findings": [
                {"rowIndex": 1, "colIndex": 4, "problem": "does_not_add_up", "reason": "1 x 40 is 40, not 70/-"},
                {"rowIndex": 5, "colIndex": None, "problem": "repeated_row", "reason": "Row {row:5} repeats row {row:4} exactly"},
            ],
            "pagesNotChecked": [{"pageIndex": 1, "why": "blurred"}],
        },
    }


def test_the_other_fields_are_the_same_with_and_without_a_review(env):
    batchId = scanned(env)
    withReview = {what: ask(env, batchId, what) for what in ("status", "result")}
    env.store.reviewSwitch = False
    withReview["status"].pop("reviewState")
    withReview["result"].pop("review")
    assert withReview == {what: ask(env, batchId, what) for what in ("status", "result")}


def test_with_the_switch_off_both_answers_are_todays(env):
    batchId = scanned(env, on=False)
    assert set(ask(env, batchId, "status")) == {"batchId", "state", "pagesProcessed", "pageCount"}
    assert set(ask(env, batchId, "result")) == {"batchId", "columns", "rows", "provenance", "lowConfidenceCells"}


def test_status_tells_when_the_review_ended(env):
    found = PAGES[2]["review"]
    for reviews, state in [((found, WAITING), "running"), ((found, {"state": "done", "findings": []}), "done"), ((found, {"state": "failed"}), "incomplete")]:
        batchId = scanned(env, withReviews(*reviews))
        assert ask(env, batchId, "status")["reviewState"] == state
        assert ask(env, batchId, "result")["review"]["state"] == state


def test_the_field_comes_back_after_redis_was_away(env, monkeypatch):
    # the app keeps polling when the field goes missing after "running"
    batchId = scanned(env, withReviews(WAITING))
    monkeypatch.setattr(env.store, "reviewOn", Mock(side_effect=[True, False, True]))
    assert [ask(env, batchId, "status").get("reviewState") for _ in range(3)] == ["running", None, "running"]


def test_a_review_nobody_finishes_ends_after_five_minutes(env):
    batchId = scanned(env, withReviews(PAGES[2]["review"], WAITING), updated_at=(now() - timedelta(minutes=6)).isoformat())
    assert ask(env, batchId, "status")["reviewState"] == "incomplete"
    review = ask(env, batchId, "result")["review"]
    assert (review["state"], len(review["findings"]), review["pagesNotChecked"]) == ("incomplete", 1, [{"pageIndex": 1, "why": "failed"}])


def test_a_scan_without_reviews_has_no_new_field(env):
    batchId = scanned(env, [{k: v for k, v in page.items() if k != "review"} for page in PAGES])
    assert "reviewState" not in ask(env, batchId, "status") and "review" not in ask(env, batchId, "result")


@pytest.mark.parametrize("state", ["open", "queued", "processing", "failed", "confirming", "confirmed"])
def test_status_does_not_look_at_reviews_before_ready(env, monkeypatch, state):
    looked = Mock(side_effect=AssertionError("looked"))
    monkeypatch.setattr(env.store, "reviewOn", looked)
    monkeypatch.setattr(env.store, "reviews", looked)
    batchId = scanned(env)
    env.store.batches[batchId]["state"] = state
    assert set(ask(env, batchId, "status")) == {"batchId", "state", "pagesProcessed", "pageCount"} | ({"reason"} if state == "failed" else set())
    looked.assert_not_called()


@pytest.mark.parametrize("reviews", [
    Mock(side_effect=RuntimeError("database hiccup")),
    Mock(return_value=[{"page_index": 0, "review": {"state": "done", "findings": [{"row": 0}]}}])])
def test_a_broken_review_never_breaks_status_or_result(env, monkeypatch, reviews):
    batchId = scanned(env)
    monkeypatch.setattr(env.store, "reviews", reviews)
    assert ask(env, batchId, "status")["state"] == "ready"
    result = ask(env, batchId, "result")
    assert len(result["rows"]) == 6 and "review" not in result


def test_confirm_works_while_the_review_is_running(env):
    batchId = scanned(env, withReviews(WAITING))
    assert ask(env, batchId, "status")["reviewState"] == "running"
    assert env.client.post(f"{URL}/{batchId}/confirm", json=BODY).status_code == 201
    assert env.store.pagesOf[batchId][0]["page_result"] is None


def test_the_photo_value_is_not_sent(env):
    batchId = scanned(env)
    for what in ("status", "result"):
        assert "the same twice" not in env.client.get(f"{URL}/{batchId}/{what}").text
