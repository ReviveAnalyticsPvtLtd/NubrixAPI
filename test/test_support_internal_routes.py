"""The support service's private routes: who they answer to, what they return and which files they touch."""
import io
import uuid
import zipfile

import psycopg2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from loguru import logger
from storage3.exceptions import StorageApiError

from api.routers import supportInternal
from api.services.support import supportFiles
from api.services.support.supportFiles import XLSX, emailFolder, fileType
from api.services.support.supportRepository import SupportRepository
from test.test_support_schema_migration import DATABASE_URL, admin, needsDatabase, rows  # noqa: F401 (fixture)

KEY = "test-only-support-key"
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 100
CUSTOMER, FILES = "/internal/support/customer", "/internal/support/files"


def workbook(*names):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name in names:
            archive.writestr(name, "x")
    return buffer.getvalue()


class Bucket:
    def __init__(self):
        self.files, self.asked, self.down = {}, [], False

    @property
    def storage(self):
        return self

    def from_(self, name):
        assert name == "SupportFiles"
        return self

    def upload(self, path, file, file_options):
        if self.down:
            raise ConnectionError("customer@example.test: storage is down")
        self.files[path] = file

    def download(self, path):
        self.asked.append(path)
        if self.down:
            raise StorageApiError("Bucket not found", "Bucket not found", 404)
        if path not in self.files:
            raise StorageApiError("Object not found", "not_found", 404)
        return self.files[path]


class Users:
    """The Users lookup, for tests that need no database."""
    def findUser(self, userId, email):
        if userId == "u1" or (email or "").lower() == "customer@example.test":
            return {"userId": "u1", "name": "Test Person"}
        return None


class Credits:
    snapshot = {"initialized": True, "monthlyTokenQuota": 3_000_000, "usedTokens": 30_000}

    def getBalanceSnapshot(self, userId):
        return self.snapshot


class Plans:
    def get(self, userId):
        return type("E", (), {"planType": "pro", "status": "active"})()


@pytest.fixture
def bucket():
    return Bucket()


@pytest.fixture
def api(monkeypatch, bucket):
    monkeypatch.setenv("SUPPORT_SERVICE_KEY", KEY)
    monkeypatch.setattr(supportFiles, "client", bucket)
    monkeypatch.setattr(supportInternal, "supportRepository", Users())
    monkeypatch.setattr(supportInternal, "creditService", Credits())
    monkeypatch.setattr(supportInternal, "subscriptionEntitlementService", Plans())
    app = FastAPI()
    app.include_router(supportInternal.router, prefix="/internal/support")
    return TestClient(app, headers={"X-Support-Key": KEY})


@pytest.fixture
def logs():
    lines = []
    sink = logger.add(lambda message: lines.append(str(message)), level="DEBUG")
    yield lines
    logger.remove(sink)


# ---- who may call ----

@pytest.mark.parametrize("headers", [
    {"X-Support-Key": ""}, {"X-Support-Key": "wrong"}, {"X-Support-Key": KEY + "x"}, {"X-Support-Key": "é".encode("latin-1")},
    {"X-Railway-Edge": "railway/asia-southeast1"}, {"X-Railway-Edge": ""},
])
def test_everyone_else_sees_a_route_that_does_not_exist(api, bucket, logs, headers):
    unknown = api.get("/no-such-route")
    for answer in (api.post(CUSTOMER, json={"userId": "u1"}, headers=headers), api.post(CUSTOMER, content=b"{", headers=headers),
                   api.post(FILES, data={"email": "a@b.test"}, files={"file": PNG}, headers=headers),
                   api.get(FILES, params={"path": "x"}, headers=headers)):
        assert (answer.status_code, answer.json()) == (unknown.status_code, unknown.json())
    assert bucket.files == {} and bucket.asked == []
    assert KEY not in "".join(logs)


@pytest.mark.parametrize("key", [None, ""])
def test_without_a_configured_key_nobody_gets_in(api, monkeypatch, key):
    monkeypatch.delenv("SUPPORT_SERVICE_KEY")
    if key is not None:
        monkeypatch.setenv("SUPPORT_SERVICE_KEY", key)
    for given in ("", KEY):
        assert api.post(CUSTOMER, json={"userId": "u1"}, headers={"X-Support-Key": given}).status_code == 404


def test_the_routes_are_not_in_the_public_documentation(api):
    assert api.app.openapi()["paths"] == {}


# ---- one customer ----

def test_a_customer_is_found_by_id_or_email(api):
    expected = {"found": True, "userId": "u1", "name": "Test Person", "plan": "pro", "status": "active",
                "credits": {"monthlyCredits": {"total": 300.0, "used": 3.0, "percentageUsed": 1.0},
                            "topupCredits": {"total": 0.0, "used": 0.0}}}
    assert api.post(CUSTOMER, json={"userId": "u1"}).json() == expected
    assert api.post(CUSTOMER, json={"email": " Customer@Example.test "}).json() == expected
    assert api.post(CUSTOMER, json={"email": "other@example.test"}).json() == {"found": False}


@pytest.mark.parametrize("body", [b"", b"{", b"[]", b"null", b"{}", b'{"userId": 1}', b'{"email": " "}', b'{"email": "a\\u0000@b.test"}'])
def test_a_request_without_an_id_or_email_is_refused(api, body):
    assert api.post(CUSTOMER, content=body).status_code == 422


def test_facts_that_could_not_be_read_are_unknown_not_zero(api, monkeypatch):
    class Down:
        def get(self, userId):
            raise ConnectionError("billing is down")

    monkeypatch.setattr(supportInternal, "subscriptionEntitlementService", Down())
    monkeypatch.setattr(Credits, "snapshot", {"initialized": False, "monthlyTokenQuota": 0, "usedTokens": 0})
    answer = api.post(CUSTOMER, json={"userId": "u1"}).json()
    assert (answer["found"], answer["plan"], answer["status"], answer["credits"]) == (True, None, None, None)


@needsDatabase
def test_letter_case_never_mixes_up_two_accounts(admin):
    tag = uuid.uuid4().hex[:8]
    rows(admin, 'alter table public."Users" add column if not exists "fullName" text')
    rows(admin, 'insert into public."Users" ("userId", email, "fullName") values (%s, %s, %s), (%s, %s, %s), (%s, %s, %s)',
         f"{tag}-1", f"One{tag}@example.test", "One", f"{tag}-2", f"two{tag}@example.test", "Two", f"{tag}-3", f"TWO{tag}@example.test", "Three")
    find = SupportRepository(lambda: psycopg2.connect(DATABASE_URL)).findUser
    assert find(None, f"one{tag}@EXAMPLE.test") == {"userId": f"{tag}-1", "name": "One"}
    assert find(None, f"TWO{tag}@example.test") == {"userId": f"{tag}-3", "name": "Three"}
    assert find(None, f"Two{tag}@example.test") is None
    assert find(f"{tag}-2", None) == {"userId": f"{tag}-2", "name": "Two"}
    assert find("nobody", None) is None


# ---- files ----

@pytest.mark.parametrize("data,name,expected", [
    (PNG, "a.txt", "image/png"), (b"\xff\xd8\xff\xe0abc", "a", "image/jpeg"), (b"%PDF-1.7\nabc", "a", "application/pdf"),
    (b"a,b\n1,2\n", "Sales.CSV", "text/csv"), (b"a log line\r\n", "a.log", "text/plain"), ("naïve".encode("cp1252"), "a.txt", "text/plain"),
    (workbook("xl/workbook.xml"), "a.xlsx", XLSX),
    (workbook("xl/workbook.xml", "xl/vbaProject.bin"), "a.xlsx", None), (workbook("word/document.xml"), "a.xlsx", None),
    (b"PK\x03\x04broken", "a.xlsx", None), (b"MZ\x90\x00\x03", "a.png", None), (b"\x00\x01\x02", "a.csv", None), (b"", "a.txt", None),
])
def test_the_content_decides_the_type(data, name, expected):
    assert fileType(data, name) == expected


def test_a_file_is_stored_under_its_sender_and_read_back(api, bucket):
    answer = api.post(FILES, data={"email": "Customer@Example.test"}, files={"file": ("../../x.png", PNG)})
    stored = answer.json()
    assert answer.status_code == 200 and (stored["type"], stored["size"]) == ("image/png", len(PNG))
    assert stored["path"].startswith(f"email/{emailFolder('customer@example.test')}/") and stored["path"].endswith(".png")
    read = api.get(FILES, params={"path": stored["path"]})
    assert (read.status_code, read.content, read.headers["content-type"]) == (200, PNG, "image/png")


def test_a_form_screenshot_can_be_read(api, bucket):
    path = supportFiles.uploadFormImage("9897c5cf-40d3-4c24-a17f-11e74fb841db", str(uuid.uuid4()), 1, PNG, "image/png")
    assert api.get(FILES, params={"path": path}).content == PNG


@pytest.mark.parametrize("path", [
    "", "/", "../AnalyticsHub/p1/sales.parquet", "email/../../AnalyticsHub/p1/sales.parquet", "user/u1/../../x/1.png",
    f"email/{'a' * 64}/../1.png", f"email/{'a' * 64}/%2e%2e.png", f"email/{'a' * 64}/1.png\n", f"email/{'a' * 64}/1.parquet",
    f"/email/{'a' * 64}/1.png", f"email/{'a' * 64}//1.png",
])
def test_only_a_support_file_path_reaches_storage(api, bucket, path):
    assert api.get(FILES, params={"path": path}).status_code == 404
    assert bucket.asked == []


def test_a_missing_file_and_a_storage_problem_are_told_apart(api, bucket):
    path = f"email/{'a' * 64}/{uuid.uuid4()}.png"
    assert api.get(FILES, params={"path": path}).json()["detail"]["errorCode"] == "FILE_NOT_FOUND"
    bucket.down = True
    assert api.get(FILES, params={"path": path}).status_code == 503


@pytest.mark.parametrize("data,files", [
    ({}, {"file": PNG}), ({"email": "no address"}, {"file": PNG}), ({"email": "a@b.test"}, {"other": PNG}),
    ({"email": "a@b.test"}, {"file": b"MZ\x00"}), ({"email": "a@b.test"}, {"file": PNG + b"0" * supportFiles.MAX_FILE_BYTES}),
    ({"email": "a@b.test"}, {"file": PNG + b"0" * (supportFiles.MAX_FILE_BYTES + 100_000)}),
])
def test_a_wrong_file_is_refused(api, bucket, data, files):
    assert api.post(FILES, data=data, files=files).status_code == 422
    assert bucket.files == {}


def test_a_failed_upload_does_not_log_the_address(api, bucket, logs):
    bucket.down = True
    assert api.post(FILES, data={"email": "customer@example.test"}, files={"file": PNG}).status_code == 503
    assert "customer@example.test" not in "".join(logs)
