"""The support migrations: their login reaches the six support tables and nothing else.

The database tests run on a disposable PostgreSQL named by SUPPORT_TEST_DATABASE_URL and skip without it.
SUPPORT_TEST_REAL_SUPABASE=1 points them at a local Supabase, whose own schemas are then checked as they are.
"""
import os
import re
from pathlib import Path

import pytest

MIGRATION = next(Path("supabase/migrations").glob("*_create_support_schema.sql"))
LEARNING = next(Path("supabase/migrations").glob("*_add_support_learning.sql"))
TABLES = {"tickets", "messages", "drafts", "attachments", "mailbox_state", "learned_answers"}


def sql() -> str:
    return " ".join(MIGRATION.read_text(encoding="utf-8").lower().split())


def test_the_migration_sets_no_password():
    statements = re.sub(r"--[^\n]*", "", MIGRATION.read_text(encoding="utf-8").lower())
    assert "password" not in statements


def test_the_files_bucket_is_private():
    assert "values ('supportfiles', 'supportfiles', false)" in sql()


DATABASE_URL = os.environ.get("SUPPORT_TEST_DATABASE_URL")
REAL_SUPABASE = os.environ.get("SUPPORT_TEST_REAL_SUPABASE") == "1"
needsDatabase = pytest.mark.skipif(not DATABASE_URL, reason="SUPPORT_TEST_DATABASE_URL is not set")

SUPABASE_STUBS = """
do $$ begin
  if not exists (select 1 from pg_roles where rolname = 'anon') then create role anon; end if;
  if not exists (select 1 from pg_roles where rolname = 'authenticated') then create role authenticated; end if;
  if not exists (select 1 from pg_roles where rolname = 'service_role') then create role service_role; end if;
end $$;
create schema if not exists auth;
create schema if not exists storage;
create table if not exists storage.buckets (id text primary key, name text, public boolean);
create table if not exists auth.users (id text primary key);
create table if not exists public."Users" ("userId" text primary key, email text);
"""


def connect(url=DATABASE_URL, **options):
    import psycopg2
    connection = psycopg2.connect(url, **options)
    connection.autocommit = True
    return connection


def rows(connection, query, *args):
    with connection.cursor() as cursor:
        cursor.execute(query, args or None)
        return cursor.fetchall() if cursor.description else []


@pytest.fixture(scope="module")
def admin():
    if not DATABASE_URL:
        pytest.skip("SUPPORT_TEST_DATABASE_URL is not set")
    connection = connect()
    if not REAL_SUPABASE:
        rows(connection, "drop schema if exists support cascade")
        rows(connection, SUPABASE_STUBS)
    rows(connection, MIGRATION.read_text(encoding="utf-8"))
    rows(connection, LEARNING.read_text(encoding="utf-8"))
    yield connection
    connection.close()


@pytest.fixture
def support(admin):
    """A real login as support_service; the migration leaves it without a password, so this test sets a throwaway one."""
    rows(admin, "alter role support_service with password 'disposable-ci-only'")
    connection = connect(user="support_service", password="disposable-ci-only")
    yield connection
    connection.close()
    rows(admin, "alter role support_service with password null")


@pytest.fixture
def ticket(admin):
    ticketId = rows(admin, "insert into support.tickets (kind, source, name, email) "
                           "values ('help', 'email', 'Test', 'customer@example.test') returning id")[0][0]
    yield ticketId
    rows(admin, "delete from support.tickets where id = %s", ticketId)


@needsDatabase
def test_applying_the_migrations_twice_is_safe(admin, ticket):
    rows(admin, MIGRATION.read_text(encoding="utf-8"))
    rows(admin, LEARNING.read_text(encoding="utf-8"))
    assert rows(admin, "select id from support.tickets where id = %s", ticket) == [(ticket,)]


@needsDatabase
def test_browser_and_service_roles_cannot_enter_the_schema(admin):
    for role in ("anon", "authenticated", "service_role", "public"):
        assert rows(admin, "select has_schema_privilege(%s, 'support', 'usage')", role) == [(False,)], role


@needsDatabase
def test_the_login_reads_adds_and_changes_support_rows(support, admin):
    assert {name for name, in rows(support, "select table_name from information_schema.tables "
                                            "where table_schema = 'support'")} == TABLES
    ticketId, required = rows(support, "insert into support.tickets (kind, source, name, email) values "
                                       "('help', 'email', 'Test', 'a@example.test') returning id, person_required")[0]
    assert ticketId >= 1001
    assert required is True
    rows(support, "update support.tickets set status = 'closed' where id = %s", ticketId)
    assert rows(support, "select status from support.tickets where id = %s", ticketId) == [("closed",)]
    rows(admin, "delete from support.tickets where id = %s", ticketId)


@needsDatabase
@pytest.mark.parametrize("statement", [
    "delete from support.tickets", "truncate support.tickets", "drop table support.tickets", "delete from support.learned_answers",
    "create table support.extra (id int)", "alter table support.tickets add column extra text",
])
def test_the_login_cannot_delete_or_reshape(support, statement):
    import psycopg2
    with pytest.raises(psycopg2.errors.InsufficientPrivilege):
        rows(support, statement)


@needsDatabase
def test_the_login_reaches_no_other_table_or_sequence(admin):
    reachable = rows(admin, """
        select n.nspname || '.' || c.relname
        from pg_class c join pg_namespace n on n.oid = c.relnamespace
        where c.relkind in ('r', 'v', 'm', 'p', 'f', 'S')
          and n.nspname not in ('support', 'pg_catalog', 'information_schema') and n.nspname !~ '^pg_(toast|temp)'
          and has_schema_privilege('support_service', n.oid, 'usage')
          and case when c.relkind = 'S' then has_sequence_privilege('support_service', c.oid, 'usage, select, update')
                   else has_table_privilege('support_service', c.oid, 'select, insert, update, delete, truncate')
                        or has_any_column_privilege('support_service', c.oid, 'select, insert, update') end
        order by 1""")
    assert reachable == []


@needsDatabase
@pytest.mark.parametrize("table", ['public."Users"', "auth.users", "storage.buckets"])
def test_a_real_read_elsewhere_is_refused(support, table):
    import psycopg2
    with pytest.raises(psycopg2.errors.InsufficientPrivilege):
        rows(support, f"select 1 from {table} limit 1")


@needsDatabase
def test_the_login_can_run_no_function_with_its_owners_rights(admin):
    reachable = rows(admin, """
        select p.oid::regprocedure::text from pg_proc p join pg_namespace n on n.oid = p.pronamespace
        where p.prosecdef and has_schema_privilege('support_service', n.oid, 'usage')
          and has_function_privilege('support_service', p.oid, 'execute') order by 1""")
    assert reachable == []


@needsDatabase
def test_the_login_is_limited(admin, support):
    assert rows(admin, "select rolcanlogin, rolsuper, rolbypassrls, rolcreaterole, rolcreatedb, rolreplication, rolconnlimit "
                       "from pg_roles where rolname = 'support_service'") == [(True, False, False, False, False, False, 8)]
    assert rows(admin, "select count(*) from pg_auth_members m join pg_roles r on r.oid = m.member "
                       "where r.rolname = 'support_service'") == [(0,)]
    assert rows(support, "show statement_timeout") == [("15s",)]


@needsDatabase
def test_a_draft_can_only_ever_have_one_reply(admin, ticket):
    import psycopg2
    draft = rows(admin, "insert into support.drafts (ticket_id, decision, decided_by, decided_at, final_text) "
                        "values (%s, 'approved', 'U1', now(), 'Hello') returning id", ticket)[0][0]
    reply = ("insert into support.messages (ticket_id, direction, kind, message_id, body, draft_id, send_state) "
             "values (%s, 'out', 'reply', %s, 'Hello', %s, 'queued')")
    rows(admin, reply, ticket, "<1@example.test>", draft)
    with pytest.raises(psycopg2.errors.UniqueViolation):
        rows(admin, reply, ticket, "<2@example.test>", draft)
    with pytest.raises(psycopg2.errors.CheckViolation):
        rows(admin, reply, ticket, "<3@example.test>", None)


@needsDatabase
def test_one_acknowledgement_and_one_waiting_draft_for_each_ticket(admin, ticket):
    import psycopg2
    ack = ("insert into support.messages (ticket_id, direction, kind, message_id, body, send_state) "
           "values (%s, 'out', 'ack', %s, 'Hello', 'queued')")
    rows(admin, ack, ticket, "<ack1@example.test>")
    with pytest.raises(psycopg2.errors.UniqueViolation):
        rows(admin, ack, ticket, "<ack2@example.test>")
    rows(admin, "insert into support.drafts (ticket_id, body) values (%s, 'one')", ticket)
    with pytest.raises(psycopg2.errors.UniqueViolation):
        rows(admin, "insert into support.drafts (ticket_id, body) values (%s, 'two')", ticket)


@needsDatabase
def test_an_approval_without_a_name_or_text_is_refused(admin, ticket):
    import psycopg2
    for values in ("'approved', null, now(), 'Hello'", "'approved', 'U1', now(), null"):
        with pytest.raises(psycopg2.errors.CheckViolation):
            rows(admin, "insert into support.drafts (ticket_id, decision, decided_by, decided_at, final_text) "
                        f"values (%s, {values})", ticket)


@needsDatabase
def test_the_same_email_is_saved_once(admin, ticket):
    import psycopg2
    email = ("insert into support.messages (ticket_id, direction, kind, message_id, body) "
             "values (%s, 'in', 'customer', '<same@example.test>', 'Hi')")
    rows(admin, email, ticket)
    with pytest.raises(psycopg2.errors.UniqueViolation):
        rows(admin, email, ticket)


@needsDatabase
def test_deleting_a_ticket_deletes_everything_on_it(admin):
    ticketId = rows(admin, "insert into support.tickets (kind, source, name, email) "
                           "values ('help', 'email', 'Test', 'gone@example.test') returning id")[0][0]
    message = rows(admin, "insert into support.messages (ticket_id, direction, kind, message_id, body) "
                          "values (%s, 'in', 'customer', '<gone@example.test>', 'Hi') returning id", ticketId)[0][0]
    draft = rows(admin, "insert into support.drafts (ticket_id, for_message_id, decision, decided_by, decided_at, final_text) "
                        "values (%s, %s, 'approved', 'U1', now(), 'Hello') returning id", ticketId, message)[0][0]
    rows(admin, "insert into support.messages (ticket_id, direction, kind, message_id, body, draft_id, send_state) "
                "values (%s, 'out', 'reply', '<reply@example.test>', 'Hello', %s, 'queued')", ticketId, draft)
    rows(admin, "insert into support.attachments (ticket_id, message_id, name, type, size) "
                "values (%s, %s, 'a.png', 'image/png', 1)", ticketId, message)
    rows(admin, "delete from support.tickets where id = %s", ticketId)
    for table in ("messages", "drafts", "attachments"):
        assert rows(admin, f"select count(*) from support.{table} where ticket_id = %s", ticketId) == [(0,)], table


@needsDatabase
def test_a_learned_answer_outlives_the_ticket_it_came_from(admin, support):
    ticketId = rows(admin, "insert into support.tickets (kind, source, name, email) "
                           "values ('help', 'email', 'Test', 'gone@example.test') returning id")[0][0]
    draft = rows(admin, "insert into support.drafts (ticket_id, decision, decided_by, decided_at, final_text) "
                        "values (%s, 'written', 'U1', now(), 'Hello') returning id", ticketId)[0][0]
    learned = rows(support, "insert into support.learned_answers (question, answer, source_draft_id) "
                            "values ('How?', 'Like this.', %s) returning id, status", draft)[0]
    assert learned[1] == "suggested"
    # what the service writes while it learns
    for statement in ("update support.learned_answers set tested_ok = true, tested_at = now() where id = %s", "update support.drafts set learned_at = now() where id = %s"):
        assert rows(support, f"{statement} returning 1", learned[0] if "answers" in statement else draft) == [(1,)]
    rows(support, "update support.mailbox_state set last_report = now()")
    rows(admin, "delete from support.tickets where id = %s", ticketId)
    assert rows(support, "select answer, source_draft_id from support.learned_answers where id = %s", learned[0]) == [("Like this.", None)]
    rows(admin, "delete from support.learned_answers where id = %s", learned[0])


@needsDatabase
def test_a_learned_answer_counts_only_with_the_name_of_who_decided(support):
    import psycopg2
    for status in ("approved", "off"):
        with pytest.raises(psycopg2.errors.CheckViolation):
            rows(support, "insert into support.learned_answers (question, answer, status) values ('How?', 'So.', %s)", status)


@needsDatabase
def test_no_other_role_reaches_a_learned_answer(admin):
    for role in ("anon", "authenticated", "service_role", "public"):
        assert rows(admin, "select has_table_privilege(%s, 'support.learned_answers', 'select')", role) == [(False,)], role
