"""PATCH /auth/resetPassword changes only the account that owns the emailed link's token.

The Supabase Auth client is the real one, on a fake Auth server, so its requests and session handling are real.
"""
import hashlib
import json
import os
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from gotrue import SyncGoTrueClient

from test.test_user_access_enforcement import FakeClient, authenticationService

SERVICE = "Bearer service-key"
ALICE = {"id": "11111111-1111-4111-8111-111111111111", "email": "alice@example.test"}
BOB = {"id": "22222222-2222-4222-8222-222222222222", "email": "bob@example.test"}
OLD = "stored-before"
NEW = "new-password"


def _authUser(account):
    return {**account, "aud": "authenticated", "app_metadata": {}, "user_metadata": {}, "created_at": "2026-01-01T00:00:00Z"}


@pytest.fixture
def reset(monkeypatch):
    from api.routers import authentication as routes
    state = SimpleNamespace(tokens={"alice-link": ALICE, "bob-link": BOB}, authPasswords={}, authStatus=None, updateStatus=None,
                            seen=[])

    def authServer(request):
        authorization = request.headers["authorization"]
        state.seen.append((request.method, request.url.path, authorization))
        if request.url.path == "/user":
            account = state.tokens.get(authorization.removeprefix("Bearer "))
            status = state.authStatus or (200 if account else 403)
            return httpx.Response(status, json=_authUser(account) if status == 200 else {"code": "bad_jwt", "message": "bad token"})
        assert authorization == SERVICE, "admin calls must keep the service key"
        if request.method == "GET":
            page = int(request.url.params["page"])
            return httpx.Response(200, json={"users": [_authUser(ALICE), _authUser(BOB)] if page == 1 else []})
        if state.updateStatus:
            return httpx.Response(state.updateStatus, json={"message": "unavailable"})
        userId = request.url.path.rsplit("/", 1)[1]
        state.authPasswords[userId] = json.loads(request.content)["password"]
        return httpx.Response(200, json=_authUser(next(a for a in (ALICE, BOB) if a["id"] == userId)))

    state.client = FakeClient([{"userId": a["id"], "email": a["email"], "password": OLD} for a in (ALICE, BOB)])
    state.client.auth = SyncGoTrueClient(
        url="http://auth.test", headers={"Authorization": SERVICE, "apikey": "service-key"}, auto_refresh_token=False,
        persist_session=False, http_client=httpx.Client(transport=httpx.MockTransport(authServer)))
    monkeypatch.setattr(routes, "authenticationService", authenticationService(state.client))
    app = FastAPI()
    app.include_router(routes.router, prefix="/auth")
    with TestClient(app) as http:
        def send(token=None, email=ALICE["email"], headers=None):
            return http.patch("/auth/resetPassword", json={"email": email, "newPassword": NEW},
                              headers=headers or ({"Authorization": f"Bearer {token}"} if token else {}))
        state.send = send
        yield state


def _stored(state):
    return {row["email"]: row["password"] for row in state.client.rows["Users"]}


def _assertNothingWritten(state):
    assert _stored(state) == {ALICE["email"]: OLD, BOB["email"]: OLD}
    assert state.authPasswords == {}


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer "}, {"Authorization": "Basic abc"},
                                     {"Authorization": "Bearer caf\u00e9".encode("latin-1")}])
def test_a_request_without_a_usable_token_is_refused(reset, headers):
    response = reset.send(headers=headers)
    assert response.status_code == 401
    assert response.json()["detail"] == {
        "status": 401, "message": "This password reset link is invalid or has expired. Please request a new one."}
    assert reset.seen == []
    _assertNothingWritten(reset)


@pytest.mark.parametrize("status", [401, 403])
def test_a_token_that_auth_does_not_accept_is_refused(reset, status):
    reset.authStatus = status
    response = reset.send("expired-link")
    assert response.status_code == 401
    assert response.json()["detail"]["message"].startswith("This password reset link is invalid or has expired.")
    _assertNothingWritten(reset)


def test_a_token_cannot_change_another_account(reset):
    response = reset.send("bob-link", email=ALICE["email"])
    assert response.status_code == 403
    assert response.json()["detail"] == {"status": 403, "message": "This password reset link belongs to a different account."}
    _assertNothingWritten(reset)


def test_the_token_owner_gets_the_new_password_in_both_places(reset):
    response = reset.send("alice-link")
    assert response.status_code == 200
    assert response.json() == {"status": "SUCCESS", "message": "Password updated successfully!"}
    hashed = hashlib.md5((NEW + os.environ["SECRET_KEY"]).encode()).hexdigest()
    assert _stored(reset) == {ALICE["email"]: hashed, BOB["email"]: OLD}
    assert reset.authPasswords == {ALICE["id"]: hashed}
    assert reset.client.auth.get_session() is None


@pytest.mark.parametrize("status", [429, 500, 503])
def test_an_auth_outage_is_not_reported_as_a_bad_link(reset, status):
    reset.authStatus = status
    assert reset.send("alice-link").status_code == 500
    _assertNothingWritten(reset)


def test_a_failed_auth_update_can_be_retried_with_the_same_link(reset):
    reset.updateStatus = 500
    assert reset.send("alice-link").status_code == 500
    reset.updateStatus = None
    assert reset.send("alice-link").status_code == 200
    assert reset.authPasswords[ALICE["id"]] == _stored(reset)[ALICE["email"]] != OLD
