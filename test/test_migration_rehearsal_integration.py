"""Replay repository migrations against a disposable synthetic legacy catalog."""

import os
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

import psycopg2
import pytest
from psycopg2.errors import InsufficientPrivilege
from psycopg2.extensions import parse_dsn

from test.test_manual_billing_postgres_integration import BASELINE


MIGRATIONS = Path(__file__).resolve().parents[1] / "supabase" / "migrations"
LEGACY_SCHEMA = Path(__file__).with_name("fixtures") / "migration_rehearsal_legacy.sql"


def test_tracked_migration_chain_and_catalog_contracts():
    url = os.environ.get("MIGRATION_REHEARSAL_TEST_DATABASE_URL")
    if not url:
        pytest.skip("requires the disposable migration_rehearsal_test database")

    uri = urlsplit(url)
    parameters = parse_dsn(url)
    assert uri.scheme in {"postgres", "postgresql"} and not uri.query
    assert parameters.get("host") in {"localhost", "127.0.0.1"}
    assert parameters.get("dbname") == "migration_rehearsal_test"

    with closing(psycopg2.connect(url)) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT to_regclass('public.subscriptions') IS NULL")
        assert cursor.fetchone()[0], "The rehearsal requires a fresh fixture database"
        cursor.execute(BASELINE)
        cursor.execute(LEGACY_SCHEMA.read_text(encoding="utf-8"))
        cursor.execute("CREATE PUBLICATION supabase_realtime")

        migrations = sorted(MIGRATIONS.glob("*.sql"))
        assert migrations, "No migrations found"
        for migration in migrations:
            try:
                cursor.execute(migration.read_text(encoding="utf-8"))
            except psycopg2.Error as exc:
                pytest.fail(f"{migration.name}: {exc}", pytrace=False)

        cursor.execute("""
            SELECT
              to_regclass('public.user_erasure_batches') IS NULL,
              to_regclass('private.retained_user_subjects') IS NOT NULL,
              to_regclass('private.payment_recovery_runtime') IS NOT NULL,
              to_regclass('public.payment_slots') IS NOT NULL,
              EXISTS (
                SELECT 1 FROM pg_publication_tables
                WHERE pubname = 'supabase_realtime'
                  AND schemaname = 'public' AND tablename = 'pricing_catalog_state'
              ),
              EXISTS (
                SELECT 1 FROM pg_class
                WHERE oid = 'public.page_visits'::regclass AND relrowsecurity
              ),
              has_table_privilege('service_role', 'public.page_visits', 'INSERT'),
              has_table_privilege('service_role', 'public.page_visits', 'SELECT'),
              NOT has_table_privilege('service_role', 'public.page_visits', 'UPDATE'),
              NOT has_table_privilege('anon', 'public.page_visits', 'SELECT'),
              (SELECT user_id FROM public."WebhookEvents") = 'migration-fixture-user'
        """)
        assert cursor.fetchone() == (True,) * 11

        # Browser roles keep only the pricing anchor; the backend role keeps its rights.
        cursor.execute("""
            SELECT c.relname, r.role, p.privilege
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            CROSS JOIN (VALUES ('anon'), ('authenticated')) r(role)
            CROSS JOIN unnest(ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE',
                'TRUNCATE', 'REFERENCES', 'TRIGGER']) p(privilege)
            WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p', 'v', 'm')
              AND has_table_privilege(r.role, c.oid, p.privilege)
            ORDER BY 1, 2, 3
        """)
        assert cursor.fetchall() == [
            ("pricing_catalog_state", "anon", "SELECT"),
            ("pricing_catalog_state", "authenticated", "SELECT"),
        ]
        cursor.execute("""
            SELECT
              NOT EXISTS (
                SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                CROSS JOIN (VALUES ('anon'), ('authenticated')) r(role)
                WHERE n.nspname = 'public' AND c.relkind = 'S'
                  AND has_sequence_privilege(r.role, c.oid, 'USAGE,SELECT,UPDATE')
              ),
              (SELECT relrowsecurity FROM pg_class WHERE oid = 'public.transformations'::regclass),
              has_table_privilege('service_role', 'public.transformations',
                  'SELECT,INSERT,UPDATE,DELETE')
        """)
        assert cursor.fetchone() == (True,) * 3

        # The unused chat table and the duplicate or dead indexes are gone; the unique
        # indexes that serve the same lookups remain.
        cursor.execute("""
            SELECT
              to_regclass('public.message_store') IS NULL,
              to_regclass('public.idx_sessions_access_token') IS NULL,
              to_regclass('public.idx_users_email') IS NULL,
              to_regclass('public.idx_credit_balances_user_unique') IS NULL,
              to_regclass('public.idx_subscriptions_canonical_lookup') IS NULL,
              to_regclass('public.idx_invoices_status_due') IS NULL,
              to_regclass('public.idx_subscriptions_one_canonical') IS NOT NULL,
              EXISTS (SELECT 1 FROM pg_index WHERE indrelid = 'public."Sessions"'::regclass AND indisunique),
              EXISTS (SELECT 1 FROM pg_index WHERE indrelid = 'public."Users"'::regclass AND indisunique
                  AND indkey::text = (SELECT attnum::text FROM pg_attribute
                      WHERE attrelid = 'public."Users"'::regclass AND attname = 'email'))
        """)
        assert cursor.fetchone() == (True,) * 9

        # Unused project JSON columns are gone; transformations follow their project.
        cursor.execute("""
            SELECT
              NOT EXISTS (SELECT 1 FROM information_schema.columns
                  WHERE table_schema = 'public' AND table_name = 'Projects'
                    AND column_name IN ('metadata', 'kpis', 'insights')),
              (SELECT data_type FROM information_schema.columns WHERE table_schema = 'public'
                  AND table_name = 'transformations' AND column_name = 'project_id') = 'text',
              EXISTS (SELECT 1 FROM pg_constraint
                  WHERE conname = 'transformations_project_id_fkey' AND confdeltype = 'c'
                    AND confrelid = 'public."Projects"'::regclass)
        """)
        assert cursor.fetchone() == (True,) * 3

        # Trial extensions and reductions share one ledger, and credit reconciliation reads it.
        cursor.execute("""
            SELECT
              to_regclass('public.admin_trial_adjustments') IS NOT NULL,
              to_regclass('public.admin_free_trial_extensions') IS NULL,
              to_regclass('public.admin_free_trial_reductions') IS NULL,
              (SELECT relrowsecurity FROM pg_class
                  WHERE oid = 'public.admin_trial_adjustments'::regclass),
              NOT has_table_privilege('anon', 'public.admin_trial_adjustments', 'SELECT'),
              has_table_privilege('service_role', 'public.admin_trial_adjustments',
                  'SELECT,INSERT,UPDATE,DELETE'),
              pg_get_functiondef('public.reconcile_credit_balance_if_no_admin_refresh(text,bigint,bigint,timestamptz,timestamptz,timestamptz)'::regprocedure)
                  LIKE '%admin_trial_adjustments%',
              has_function_privilege('service_role',
                  'public.reconcile_credit_balance_if_no_admin_refresh(text,bigint,bigint,timestamptz,timestamptz,timestamptz)',
                  'EXECUTE')
        """)
        assert cursor.fetchone() == (True,) * 8

        cursor.execute("CREATE TABLE public.browser_role_default_probe (id integer)")
        cursor.execute("""
            SELECT has_table_privilege('anon', 'public.browser_role_default_probe', 'SELECT'),
                   has_table_privilege('authenticated', 'public.browser_role_default_probe', 'SELECT')
        """)
        assert cursor.fetchone() == (False, False)

        cursor.execute("SAVEPOINT browser_role_probe")
        cursor.execute("SET LOCAL ROLE anon")
        with pytest.raises(InsufficientPrivilege):
            cursor.execute("SELECT count(*) FROM public.transformations")
        cursor.execute("ROLLBACK TO SAVEPOINT browser_role_probe")
        cursor.execute("SET LOCAL ROLE service_role")
        cursor.execute("SELECT count(*) FROM public.transformations")
        assert cursor.fetchone()[0] == 1
        cursor.execute("RESET ROLE")
        cursor.execute('''DELETE FROM public."Projects"''')
        cursor.execute("SELECT count(*) FROM public.transformations")
        assert cursor.fetchone()[0] == 0
        # Closing the connection rolls back the rehearsal. The separate release
        # contract directory is outside the migration chain by design.
