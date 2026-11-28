import datetime
import os

import httpx
import pytest
from fastapi.security import HTTPAuthorizationCredentials
from jose import jwt
from supabase import ClientOptions

from test.test_user_access_enforcement import FakeClient
import utils.supabaseClient as supabaseClient
from utils.supabaseClient import ReadRetryTransport, createSupabaseClient


class FlakyTransport(httpx.BaseTransport):
    """Fails the first `failures` requests the way a dropped connection does."""

    def __init__(self, failures, error=httpx.RemoteProtocolError):
        self.failures = failures
        self.error = error
        self.methods = []

    def handle_request(self, request):
        self.methods.append(request.method)
        if len(self.methods) <= self.failures:
            raise self.error("Server disconnected", request=request)
        return httpx.Response(200, json=[{"ok": True}], request=request)


def send(transport, method):
    with httpx.Client(transport=transport, base_url="http://supabase.test") as client:
        return client.request(method, "/rest/v1/Sessions")


@pytest.mark.parametrize("error", [httpx.RemoteProtocolError, httpx.ReadError])
def test_read_is_retried_once_on_a_dropped_connection(error):
    inner = FlakyTransport(failures=1, error=error)

    response = send(ReadRetryTransport(inner), "GET")

    assert response.status_code == 200
    assert inner.methods == ["GET", "GET"]


def test_read_retries_only_once():
    inner = FlakyTransport(failures=2)

    with pytest.raises(httpx.RemoteProtocolError):
        send(ReadRetryTransport(inner), "GET")

    assert inner.methods == ["GET", "GET"]


@pytest.mark.parametrize("method", ["POST", "PATCH", "PUT", "DELETE"])
def test_write_is_never_retried(method):
    # The server may already have applied it; a conditional update retried after
    # it succeeded would report that it matched nothing.
    inner = FlakyTransport(failures=1)

    with pytest.raises(httpx.RemoteProtocolError):
        send(ReadRetryTransport(inner), method)

    assert inner.methods == [method]


class ClosableBody(httpx.SyncByteStream):
    def __init__(self, body):
        self.body = body
        self.closed = False

    def __iter__(self):
        yield self.body

    def close(self):
        self.closed = True


class GatewayTransport(httpx.BaseTransport):
    """Answers each request with the next status in `statuses`, the way the gateway answers when it can't reach the database."""

    def __init__(self, *statuses):
        self.statuses = list(statuses)
        self.methods = []
        self.bodies = []

    def handle_request(self, request):
        self.methods.append(request.method)
        status = self.statuses.pop(0) if self.statuses else 200
        if status == 200:
            body = ClosableBody(b'[{"ok": true}]')
            headers = {"Content-Type": "application/json"}
        else:
            body = ClosableBody(b"upstream connect error or disconnect/reset before headers. reset reason: connection termination")
            headers = {"Content-Type": "text/plain"}
        self.bodies.append(body)
        return httpx.Response(status, headers=headers, stream=body, request=request)


@pytest.mark.parametrize("method", ["GET", "HEAD"])
@pytest.mark.parametrize("status", [502, 503, 504])
def test_read_is_retried_once_when_the_gateway_fails_it(status, method):
    inner = GatewayTransport(status)

    response = send(ReadRetryTransport(inner), method)

    assert response.status_code == 200
    assert inner.methods == [method, method]
    assert inner.bodies[0].closed  # the failed answer gives its connection back


def test_gateway_failure_is_retried_only_once():
    inner = GatewayTransport(503, 503)

    response = send(ReadRetryTransport(inner), "GET")

    assert response.status_code == 503
    assert inner.methods == ["GET", "GET"]


@pytest.mark.parametrize("status", [400, 401, 404, 500])
def test_other_error_answers_are_not_retried(status):
    inner = GatewayTransport(status)

    response = send(ReadRetryTransport(inner), "GET")

    assert response.status_code == status
    assert inner.methods == ["GET"]


@pytest.mark.parametrize("method", ["POST", "PATCH", "PUT", "DELETE"])
def test_write_is_never_retried_after_a_gateway_failure(method):
    inner = GatewayTransport(503)

    response = send(ReadRetryTransport(inner), method)

    assert response.status_code == 503
    assert inner.methods == [method]


def resilientClient():
    return createSupabaseClient(
        os.environ["SUPABASE_URL"],
        os.environ["SUPABASE_KEY"],
        ClientOptions(auto_refresh_token=False, persist_session=False),
    )


def assertResilientRestSession(postgrest):
    transport = postgrest.session._transport
    assert isinstance(transport, ReadRetryTransport)
    pool = transport._transport._pool
    # httpcore checks an idle HTTP/1.1 connection for a server-side close before reuse; it has no such check for HTTP/2.
    assert pool._http1 is True
    assert pool._http2 is False


def test_client_sends_rest_traffic_over_http1_with_read_retry():
    client = resilientClient()

    assertResilientRestSession(client.postgrest)
    assert client.options.httpx_client is None  # storage and auth keep their own clients


def test_client_stays_resilient_after_postgrest_is_rebuilt():
    client = resilientClient()
    client.postgrest

    client._postgrest = None  # what the library does on an auth state change

    assertResilientRestSession(client.postgrest)


def test_query_builder_read_survives_a_dropped_connection():
    client = resilientClient()
    flaky = FlakyTransport(failures=1)
    client.postgrest.session._transport._transport = flaky

    rows = client.table("Sessions").select("*").eq("accessToken", "token").execute().data

    assert rows == [{"ok": True}]
    assert flaky.methods == ["GET", "GET"]


class WarningRecorder:
    # Several test modules replace utils.logger in sys.modules, so the test records through the module's own name.
    def __init__(self):
        self.lines = []

    def warning(self, message, *args):
        self.lines.append(message.format(*args))


def test_session_lookup_survives_a_gateway_503(monkeypatch):
    # 7 Nov 2026: one gateway 503 on the session check's Sessions read answered the request 500.
    client = resilientClient()
    gateway = GatewayTransport(503)
    client.postgrest.session._transport._transport = gateway
    recorder = WarningRecorder()
    monkeypatch.setattr(supabaseClient, "logger", recorder)

    rows = client.table("Sessions").select("*").eq("accessToken", "secret-session-token").limit(1).execute().data

    assert rows == [{"ok": True}]
    assert gateway.methods == ["GET", "GET"]
    assert len(recorder.lines) == 1 and "503" in recorder.lines[0] and "/rest/v1/Sessions" in recorder.lines[0]
    assert "secret-session-token" not in recorder.lines[0]  # the query string carries the session token


def test_query_builder_update_is_not_retried():
    client = resilientClient()
    flaky = FlakyTransport(failures=1)
    client.postgrest.session._transport._transport = flaky

    with pytest.raises(httpx.RemoteProtocolError):
        client.table("Sessions").update({"lastActivity": "now"}).eq("accessToken", "token").execute()

    assert flaky.methods == ["PATCH"]


class DroppingUpdateClient(FakeClient):
    def table(self, tableName):
        query = super().table(tableName)
        execute = query.execute

        def dropOnUpdate():
            if query.operation == "update":
                raise httpx.RemoteProtocolError("Server disconnected")
            return execute()

        query.execute = dropOnUpdate
        return query


def test_failed_last_activity_write_does_not_fail_session_check(monkeypatch):
    from api import commons

    email = "active@example.com"
    token = jwt.encode(
        {
            "userId": "user-1",
            "email": email,
            "sessionStartTime": str(datetime.datetime.now(datetime.timezone.utc)),
        },
        os.environ["SECRET_KEY"],
        "HS256",
    )
    monkeypatch.setattr(commons, "client", DroppingUpdateClient(
        [{"userId": "user-1", "email": email, "isBanned": False}],
        sessions=[{
            "userId": "user-1",
            "email": email,
            "accessToken": token,
            "expiresAt": "2099-01-01T00:00:00+00:00",
        }],
    ))

    verified = commons._verifyTokenInternal(
        HTTPAuthorizationCredentials(scheme="Bearer", credentials=token),
        checkExpiry=False,
    )

    assert verified == token
