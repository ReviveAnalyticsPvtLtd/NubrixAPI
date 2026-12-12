"""The scan batch migration: browser roles get nothing, and its SQL functions keep uploads and processing in order.

The function tests run on a disposable PostgreSQL named by SCAN_TEST_DATABASE_URL and skip without it.
"""
import os
import uuid
from pathlib import Path

import pytest

MIGRATION = next(Path("supabase/migrations").glob("*_create_scan_batches.sql"))


def sql() -> str:
    return " ".join(MIGRATION.read_text(encoding="utf-8").lower().split())


def test_browser_roles_get_no_rights_on_the_tables_or_functions():
    text = sql()
    assert "alter table public.scan_batches enable row level security;" in text
    assert "alter table public.scan_batch_pages enable row level security;" in text
    assert "alter table public.scan_usage enable row level security;" in text
    assert ("revoke all on table public.scan_batches, public.scan_batch_pages, public.scan_usage "
            "from anon, authenticated;") in text
    for signature in ("scan_put_page(uuid, integer, text)", "scan_start(uuid, integer)",
                      "scan_status(uuid)", "scan_open_batches(text, text)"):
        assert f"revoke all on function public.{signature} from public, anon, authenticated;" in text
        assert f"grant execute on function public.{signature} to service_role;" in text


def test_the_page_bucket_is_private():
    assert "values ('scanpages', 'scanpages', false)" in sql()


def test_a_batch_holds_at_most_150_pages_by_its_key():
    text = sql()
    assert "check (page_index between 0 and 149)" in text
    assert "primary key (batch_id, page_index)" in text


DATABASE_URL = os.environ.get("SCAN_TEST_DATABASE_URL")
needsDatabase = pytest.mark.skipif(not DATABASE_URL, reason="SCAN_TEST_DATABASE_URL is not set")

SUPABASE_STUBS = """
create extension if not exists pgcrypto;
do $$ begin
  if not exists (select 1 from pg_roles where rolname = 'anon') then create role anon; end if;
  if not exists (select 1 from pg_roles where rolname = 'authenticated') then create role authenticated; end if;
  if not exists (select 1 from pg_roles where rolname = 'service_role') then create role service_role; end if;
end $$;
create schema if not exists storage;
create table if not exists storage.buckets (id text primary key, name text, public boolean);
"""


@pytest.fixture
def db():
    import psycopg2
    connection = psycopg2.connect(DATABASE_URL)
    connection.autocommit = True
    with connection.cursor() as cursor:
        cursor.execute("drop table if exists public.scan_batch_pages, public.scan_batches, public.scan_usage cascade")
        cursor.execute(SUPABASE_STUBS)
        cursor.execute(MIGRATION.read_text(encoding="utf-8"))
    yield connection
    connection.close()


def one(db, query, *args):
    with db.cursor() as cursor:
        cursor.execute(query, args)
        return cursor.fetchone()


def newBatch(db, user="u1", state="open", started=None) -> str:
    return str(one(db, "insert into public.scan_batches (project_id, user_id, state, processing_started_at) "
                       "values ('p1', %s, %s, %s) returning batch_id", user, state, started)[0])


def put(db, batch, index, path=None):
    return one(db, "select * from public.scan_put_page(%s, %s, %s)", batch, index, path or f"p/{uuid.uuid4()}.jpg")


@needsDatabase
def test_a_page_is_accepted_while_open_and_a_reupload_replaces_it(db):
    batch = newBatch(db)
    assert put(db, batch, 0, "p/a.jpg") == ("ok", None)
    assert put(db, batch, 0, "p/b.jpg") == ("ok", "p/a.jpg")
    assert one(db, "select count(*), max(storage_path) from public.scan_batch_pages where batch_id = %s", batch) == (1, "p/b.jpg")


@needsDatabase
def test_a_page_after_process_is_refused_and_never_counted(db):
    batch = newBatch(db)
    put(db, batch, 0)
    assert one(db, "select public.scan_start(%s, 600)", batch) == ("started",)
    assert put(db, batch, 1) == ("closed", None)
    assert one(db, "select page_count from public.scan_status(%s)", batch) == (1,)


@needsDatabase
def test_pages_for_a_confirmed_or_missing_batch_are_refused(db):
    assert put(db, newBatch(db, state="confirmed"), 0) == ("confirmed", None)
    assert put(db, str(uuid.uuid4()), 0) == ("missing", None)


@needsDatabase
def test_process_closes_uploads_once(db):
    batch = newBatch(db)
    put(db, batch, 0)
    assert one(db, "select public.scan_start(%s, 600)", batch) == ("started",)
    assert one(db, "select public.scan_start(%s, 600)", batch) == ("queued",)
    assert one(db, "select attempts from public.scan_batches where batch_id = %s", batch) == (1,)


@needsDatabase
def test_process_refuses_an_empty_or_missing_batch(db):
    assert one(db, "select public.scan_start(%s, 600)", newBatch(db)) == ("empty",)
    assert one(db, "select public.scan_start(%s, 600)", str(uuid.uuid4())) == ("missing",)


@needsDatabase
def test_the_daily_limit_counts_pages_started_in_the_last_day(db):
    earlier = newBatch(db)
    for index in range(3):
        put(db, earlier, index)
    one(db, "select public.scan_start(%s, 600)", earlier)
    batch = newBatch(db)
    put(db, batch, 0)
    put(db, batch, 1)
    assert one(db, "select public.scan_start(%s, 4)", batch) == ("limit",)
    assert one(db, "select state from public.scan_batches where batch_id = %s", batch) == ("open",)
    assert one(db, "select public.scan_start(%s, 5)", batch) == ("started",)


@needsDatabase
def test_discarding_a_started_batch_does_not_give_back_its_pages(db):
    earlier = newBatch(db)
    for index in range(3):
        put(db, earlier, index)
    one(db, "select public.scan_start(%s, 600)", earlier)
    with db.cursor() as cursor:
        cursor.execute("delete from public.scan_batches where batch_id = %s", (earlier,))
    batch = newBatch(db)
    for index in range(3):
        put(db, batch, index)
    assert one(db, "select public.scan_start(%s, 5)", batch) == ("limit",)
    assert one(db, "select public.scan_start(%s, 6)", batch) == ("started",)


@needsDatabase
def test_starting_a_batch_left_open_for_hours_counts_as_fresh_progress(db):
    batch = newBatch(db)
    put(db, batch, 0)
    with db.cursor() as cursor:
        cursor.execute("update public.scan_batches set last_progress_at = now() - interval '3 hours' where batch_id = %s",
                       (batch,))
    one(db, "select public.scan_start(%s, 600)", batch)
    assert one(db, "select last_progress_at > now() - interval '1 minute', processing_started_at is not null "
                   "from public.scan_batches where batch_id = %s", batch) == (True, True)


@needsDatabase
def test_status_counts_pages_and_processed_pages(db):
    batch = newBatch(db)
    put(db, batch, 0)
    put(db, batch, 1)
    with db.cursor() as cursor:
        cursor.execute("update public.scan_batch_pages set processed = true where batch_id = %s and page_index = 0", (batch,))
    assert one(db, "select state, page_count, pages_processed from public.scan_status(%s)", batch) == ("open", 2, 1)


@needsDatabase
def test_the_open_list_leaves_out_confirmed_batches_and_other_users(db):
    shown = newBatch(db)
    put(db, shown, 0)
    newBatch(db, state="confirmed")
    newBatch(db, state="confirming")
    newBatch(db, user="u2")
    with db.cursor() as cursor:
        cursor.execute("select batch_id::text, page_count from public.scan_open_batches('p1', 'u1')")
        assert cursor.fetchall() == [(shown, 1)]


@needsDatabase
def test_a_failed_batch_needs_a_reason(db):
    import psycopg2
    with pytest.raises(psycopg2.errors.CheckViolation):
        newBatch(db, state="failed")


@needsDatabase
def test_the_private_photo_bucket_is_created_where_storage_exists(db):
    assert one(db, "select public from storage.buckets where id = 'ScanPages'") == (False,)
