"""Account erasure also deletes the user's support tickets, messages and files, and nobody else's."""
import uuid

import psycopg2
import pytest

from api.services.support.supportErasure import countSupportRows, deleteSupportRows, supportInventory
from api.services.support.supportFiles import emailFolder
from api.services.userErasureRepository import UserErasureRepository
from nubrix.triggers.tasks.userErasureTask import UserErasureExternalCleanup, UserErasureTask
from test.test_support_schema_migration import DATABASE_URL, admin, needsDatabase, rows  # noqa: F401 (fixture)
from test.test_user_erasure_task import FakeAudit, FakeExternalCleanup, FakeRepository


class Bucket:
    """SupportFiles, listed folder by folder as Supabase Storage does."""

    def __init__(self, paths=(), missing=False, stuck=False):
        self.paths, self.missing, self.stuck = set(paths), missing, stuck

    def list(self, path="", options=None):
        if self.missing:
            raise RuntimeError("{'statusCode': 404, 'error': 'Bucket not found'}")
        below = sorted({p[len(path) + 1:].split("/", 1)[0] for p in self.paths if p.startswith(f"{path}/")})
        return [{"name": n, "id": "1", "metadata": {}} if f"{path}/{n}" in self.paths else {"name": n, "id": None} for n in below]

    def remove(self, paths):
        if not self.stuck:
            self.paths.difference_update(paths)


def cleanupWith(bucket):
    client = type("Client", (), {"storage": type("Storage", (), {"from_": lambda self, name: {"SupportFiles": bucket}[name]})()})()
    return UserErasureExternalCleanup(client=client, redisClient=object(), cacheInvalidator=lambda _: None)


HASH = emailFolder("gone@example.test")
OTHER_HASH = emailFolder("other@example.test")


def test_both_folders_and_the_listed_files_are_removed():
    others = {f"email/{OTHER_HASH}/keep.png", "user/u2/s/1.png", "user/u10/s/1.png"}
    bucket = Bucket({"user/u1/s1/1.png", "user/u1/s2/1.png", f"email/{HASH}/a.pdf", f"email/{OTHER_HASH}/on-their-ticket.png"} | others)
    support = {"emailHashes": [HASH], "files": [f"email/{OTHER_HASH}/on-their-ticket.png", "user/u1/s1/1.png"]}
    assert cleanupWith(bucket).deleteSupportFiles("u1", support) == {"supportObjectsDeleted": 4}
    assert bucket.paths == others
    assert cleanupWith(bucket).deleteSupportFiles("u1", {"emailHashes": [HASH], "files": []}) == {"supportObjectsDeleted": 0}


def test_files_that_stay_fail_the_step():
    with pytest.raises(RuntimeError, match="support storage remains"):
        cleanupWith(Bucket({"user/u1/s/1.png"}, stuck=True)).deleteSupportFiles("u1", {"emailHashes": [], "files": []})


def test_a_backend_without_the_support_bucket_has_nothing_to_remove():
    support = {"emailHashes": [HASH], "files": []}
    assert cleanupWith(Bucket(missing=True)).deleteSupportFiles("u1", support) == {"supportObjectsDeleted": 0}


def test_a_retry_after_the_account_row_is_gone_uses_the_saved_address_hash():
    repository, external = FakeRepository(), FakeExternalCleanup()
    # what the first run stored; the lookup now finds neither the account nor its tickets
    repository.request["resource_manifest"] = {"projectIds": [], "workspaceIds": [], "support": {"emailHashes": [HASH], "files": ["x"]}}
    task = UserErasureTask(repository=repository, externalCleanup=external, auditService=FakeAudit(), enqueue=lambda _: None)
    assert task.execute("request-1")["status"] == "COMPLETED"
    saved = {"emailHashes": [HASH], "files": ["x"]}
    # once in its own step, once more just before the account is reported as erased
    assert external.supportCalls == [("user-1", saved)] * 2
    assert repository.supportCalls == [("rows", "user-1", (HASH,))] * 2


def ticket(connection, email, userId=None):
    source = "form" if userId else "email"
    return rows(connection, "insert into support.tickets (kind, source, name, email, user_id, submission_id) "
                            "values ('help', %s, 'Test', %s, %s, %s) returning id", source, email, userId, str(uuid.uuid4()))[0][0]


def message(connection, ticketId, sender, path=None, ignored=False):
    messageId = rows(connection, "insert into support.messages (ticket_id, direction, kind, message_id, sender_email, ignored_reason) "
                                 "values (%s, 'in', %s, %s, %s, %s) returning id",
                     ticketId, "ignored" if ignored else "customer", f"<{uuid.uuid4()}@example.test>", sender, "auto" if ignored else None)[0][0]
    if path:
        rows(connection, "insert into support.attachments (ticket_id, message_id, name, type, size, storage_path) "
                         "values (%s, %s, 'a', 'image/png', 1, %s)", ticketId, messageId, path)
    return messageId


@needsDatabase
def test_only_the_users_rows_are_deleted(admin):
    tag = uuid.uuid4().hex[:8]
    userId, address, other = f"u-{tag}", f"Gone.{tag}@Example.test", f"other.{tag}@example.test"
    rows(admin, 'insert into public."Users" ("userId", email) values (%s, %s)', userId, address)
    form, byEmail = ticket(admin, address, userId), ticket(admin, address.lower())
    theirs = ticket(admin, other)
    message(admin, form, address, f"user/{userId}/s/1.png")
    message(admin, byEmail, address.upper(), "email/own/1.png")
    message(admin, byEmail, other, "email/other/on-users-ticket.png")
    kept = message(admin, theirs, other, "email/other/kept.png")
    removed = message(admin, theirs, address, "email/own/2.png")
    ignored = message(admin, None, address, ignored=True)

    with admin.cursor() as cursor:
        support = supportInventory(cursor, userId)
        assert support == {"emailHashes": [emailFolder(address)], "files": [
            "email/other/on-users-ticket.png", "email/own/1.png", "email/own/2.png", f"user/{userId}/s/1.png"]}
        assert countSupportRows(cursor, userId) == 1
        deleteSupportRows(cursor, userId, support["emailHashes"])
        assert countSupportRows(cursor, userId) == 0
        deleteSupportRows(cursor, userId, support["emailHashes"])
    assert rows(admin, "select id from support.tickets where id = any(%s)", [form, byEmail, theirs]) == [(theirs,)]
    assert rows(admin, "select id from support.messages where id = any(%s)", [kept, removed, ignored]) == [(kept,)]
    assert rows(admin, "select storage_path from support.attachments where ticket_id = any(%s)", [form, byEmail, theirs]) == [
        ("email/other/kept.png",)]


@needsDatabase
def test_leftovers_are_reported(admin):
    userId = f"u-{uuid.uuid4().hex[:8]}"
    repository = UserErasureRepository(lambda: psycopg2.connect(DATABASE_URL))
    repository._tableExists = lambda cursor, name: False
    assert repository.verifyDatabaseErasure(userId) == {}
    ticket(admin, "a@example.test", userId)
    assert repository.verifyDatabaseErasure(userId) == {"support.tickets": 1}
    repository.deleteSupportData(userId, [])
    assert repository.verifyDatabaseErasure(userId) == {}


@needsDatabase
def test_erasure_works_before_the_support_tables_exist(admin):
    with psycopg2.connect(DATABASE_URL) as connection, connection.cursor() as cursor:
        cursor.execute("drop schema support cascade")  # undone below
        assert supportInventory(cursor, "u1") == {"emailHashes": [], "files": []}
        deleteSupportRows(cursor, "u1", [HASH])
        assert countSupportRows(cursor, "u1") == 0
        connection.rollback()
    connection.close()
