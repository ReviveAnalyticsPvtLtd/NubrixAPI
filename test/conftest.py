import os

import dotenv

# Tests take no application settings from the shell or from .env: scripts imported by tests must not reload .env.
# Child processes do not run this file, so they get this cleaned environment and must not read .env either.
dotenv.load_dotenv = lambda *args, **kwargs: False
_APP_SETTINGS = {
    "BILLING_ADMIN_USER_IDS", "BREVO_API_BASE_URL", "BREVO_SENDER_EMAIL", "BREVO_SENDER_NAME",
    "CREDIT_USAGE_SPOOL_DIR", "DASHBOARD_BASE_URL", "DOMAIN_FILE_URL", "FILE_URL",
    "GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_GENAI_USE_VERTEXAI", "LOGTAIL_HOST",
    "NOTIFICATION_DISPATCH_ENABLED", "NOTIFICATION_RECONCILIATION_ENABLED", "PRICING_PROXY_SECRET",
    "SLACK_ALERT_WEBHOOK_URL",
    "SUBSCRIPTION_EDITABLE_CHECKOUT_ENABLED", "SUBSCRIPTION_MODEL_PHASE", "SUPABASE_ANON_KEY",
    "SUPABASE_KEY_OLD", "TRIAL_EXPIRY_EMAIL_MODE", "USER_ERASURE_HMAC_SECRET", "WEB_WORKERS",
}
for _key in list(os.environ):
    if (_key in _APP_SETTINGS or _key.endswith(("_API_KEY", "_EMAIL_URL"))
            or _key.startswith(("LANGFUSE_", "LANGSMITH_", "LANGCHAIN_"))
            # Celery reads its broker URL, and libpq its PG* settings, over the dummies below
            or _key.startswith(("CELERY_", "PG")) or _key == "MANUAL_CHECKOUT_TTL_SECONDS"):
        del os.environ[_key]

# Unit tests must never inherit the application's configured database URL.
# Real integration fixtures use MANUAL_BILLING_TEST_DATABASE_URL explicitly.
os.environ["DATABASE_URL"] = "postgresql://test:test@127.0.0.1:1/blocked_unit_database"
os.environ["LOGTAIL_TOKEN"] = ""
for _key in ('RAZORPAY_KEY_ID','RAZORPAY_KEY_SECRET','RAZORPAY_WEBHOOK_SECRET','BREVO_API_KEY'):
    os.environ[_key] = 'test-only'

# Enough dummy config for modules that read env at import time. Individual
# tests still mock Redis, Supabase, and payment providers themselves.
os.environ["SUPABASE_URL"] = "http://localhost:1"
os.environ["SUPABASE_KEY"] = "test-key"
os.environ["SECRET_KEY"] = "test-secret"
# Nothing listens on port 1. Redis integration tests use MANUAL_BILLING_TEST_REDIS_URL.
os.environ["REDIS_HOST"] = "127.0.0.1"
os.environ["REDIS_PORT"] = "1"
os.environ["REDIS_PASSWORD"] = ""
os.environ["GEMINI_API_KEY"] = "test-key"
os.environ["GROQ_API_KEY"] = "test-key"

# Sandbox tests run as the developer's own uid outside the image, which sets SANDBOX_RUN_ROOT.
os.environ.setdefault("SANDBOX_ALLOW_SAME_UID", "1")

# Automatic-capture rules cutover; unset blocks new Orders by design.
os.environ["PAYMENT_RULES_EFFECTIVE_AT"] = "2026-01-01T00:00:00+00:00"


import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _freshProductAccessCache():
    """The plan check remembers answers per process; no test may inherit another's."""
    import sys
    commons = sys.modules.get("api.commons")
    if commons is not None and hasattr(commons, "productAccessCache"):
        commons.productAccessCache.clear()
    yield


@pytest.fixture(autouse=True)
def _freshPaymentWorkerHeartbeat(request):
    """The recovery/refund worker deploys with the backend and beats every minute; Pay requires it.

    Refreshed before every PostgreSQL test that uses the shared manual-billing or live-schema
    database, so a slow run can never leave it stale. Every purpose's Pay requires it. Tests that
    need a stale worker make it stale in their own body.
    """
    if os.environ.get('RUN_MANUAL_BILLING_INTEGRATION') != '1':
        return
    import psycopg2
    for fixture in ('postgres', 'actualSchema'):
        if fixture not in request.fixturenames:
            continue
        url = request.getfixturevalue(fixture)
        with psycopg2.connect(url) as db, db.cursor() as cursor:
            cursor.execute('''DO $$ BEGIN IF to_regclass('private.payment_recovery_runtime') IS NOT NULL THEN
                INSERT INTO private.payment_recovery_runtime(singleton,worker_seen_at) VALUES(true,clock_timestamp())
                ON CONFLICT(singleton) DO UPDATE SET worker_seen_at=EXCLUDED.worker_seen_at; END IF; END $$''')
        db.close()


@pytest.fixture(autouse=True)
def _schemaCacheFailsFast(request):
    """No test may wait on a Redis that isn't there.

    `invalidate_data_cache` and `tableSchemas` reach Redis through `utils.tableSchemas._client`; here it raises
    ConnectionError at once, so the real swallow-and-warn path runs everywhere. test_table_schemas.py uses its own fakes.
    """
    if request.node.fspath.basename == "test_table_schemas.py":
        yield
        return
    from unittest import mock

    with mock.patch("utils.tableSchemas._client", side_effect=ConnectionError("no Redis in unit tests")):
        yield


class _ThreadLocks:
    """Stands in for Redis behind utils.dashboardLock: one in-process lock per name, so no test reaches Redis.

    `waiting` counts acquires blocked on a held lock, so a test can see a writer wait.
    """

    def __init__(self):
        import threading
        self._guard = threading.Lock()
        self._locks = {}
        self.waiting = 0

    def lock(self, name, timeout=None, blocking_timeout=None, thread_local=True):
        import threading
        from redis.exceptions import LockNotOwnedError
        # A thread-local token breaks `async with`, which takes and gives back the lock on different threads.
        assert not thread_local, "dashboard locks must not use thread-local tokens"
        locks = self
        with self._guard:
            held = self._locks.setdefault(name, threading.Lock())

        class _Lock:
            owned = False

            def acquire(self):
                if held.acquire(blocking=False):
                    self.owned = True
                    return True
                with locks._guard:
                    locks.waiting += 1
                try:
                    self.owned = held.acquire(timeout=-1 if blocking_timeout is None else blocking_timeout)
                finally:
                    with locks._guard:
                        locks.waiting -= 1
                return self.owned

            def release(self):
                if not self.owned:
                    raise LockNotOwnedError("not held")
                self.owned = False
                held.release()

        return _Lock()


@pytest.fixture(autouse=True)
def _dashboardLocksInProcess():
    # Not through monkeypatch: an autouse fixture that requests it sets monkeypatch up before _schemaCacheFailsFast,
    # so a test's own monkeypatch of tableSchemas._client then restores that fixture's mock after it ended.
    from utils import dashboardLock
    saved = dashboardLock._client
    dashboardLock._client = _ThreadLocks()
    yield
    dashboardLock._client = saved


SLACK_TEST_WEBHOOK = "https://hooks.slack.test/services/T0/B0/x"


class _FakeAlertRedis:
    def __init__(self, keys, state):
        self.keys, self.state = keys, state

    def set(self, key, value, nx=False, ex=None):
        if self.state["brokenRedis"]:
            import redis
            raise redis.ConnectionError("down")
        if nx and key in self.keys:
            return None
        self.keys[key] = ex
        return True

    def delete(self, key):
        self.keys.pop(key, None)

    def close(self):
        pass


@pytest.fixture
def slackAlerts(monkeypatch):
    """Records Slack alert posts instead of sending them; Redis keys live in a dict.

    Returns (posts, keys, state): posts are (url, {"text": ...}); set state["statuses"] to a list of
    HTTP answers to return in turn (default 200), state["brokenRedis"] to make Redis fail.
    """
    import utils.slackAlert as slackAlert
    posts, keys = [], {}
    state = {"brokenRedis": False, "statuses": []}

    def fakePost(url, text):
        posts.append((url, {"text": text}))
        return state["statuses"].pop(0) if state["statuses"] else 200

    monkeypatch.setenv("SLACK_ALERT_WEBHOOK_URL", SLACK_TEST_WEBHOOK)
    monkeypatch.setattr(slackAlert, "_post", fakePost)
    monkeypatch.setattr(slackAlert, "_redisClient", lambda: _FakeAlertRedis(keys, state))
    monkeypatch.setattr(slackAlert, "_lastLocalAlert", {})
    return posts, keys, state
