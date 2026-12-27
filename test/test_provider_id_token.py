"""POST /auth/loginWithProvider takes the account from the provider's ID token when one is sent.

Tokens are signed with keys made here, and the backend reads the public half from a local server standing in for the provider.
"""
import base64
import hashlib
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from fastapi.testclient import TestClient
from jose import jwk, jwt

from test.test_user_access_enforcement import FakeClient, successfulAuthenticationService

EMAIL = "member@example.test"
OTHER = "other@example.test"
OUR_TENANT = "11111111-1111-4111-8111-111111111111"
OTHER_TENANT = "22222222-2222-4222-8222-222222222222"
PERSONAL_TENANT = "9188040d-6c67-4c5b-b112-36a304b66dad"
# Tokens are made when the tests are collected, which can be long before they run.
LIFETIME = 86400
MICROSOFT = "https://login.microsoftonline.com/{}/v2.0"


def _pem():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()


KEY, NEXT_KEY, STRANGER = _pem(), _pem(), _pem()


def _published(pem, kid, **extra):
    public = jwk.construct(pem, "RS256").public_key().to_dict()
    return {k: v.decode() if isinstance(v, bytes) else v for k, v in public.items()} | {"kid": kid, "use": "sig"} | extra


def google(**changes):
    now = int(time.time())
    # at_hash is in every real Google token; the backend has no access token to compare it with.
    return {"iss": "https://accounts.google.com", "aud": "google-web", "sub": "google-subject", "email": EMAIL, "email_verified": True,
            "at_hash": "x", "iat": now, "exp": now + LIFETIME} | changes


def microsoft(tid=OUR_TENANT, **changes):
    now = int(time.time())
    return {"iss": MICROSOFT.format(tid), "tid": tid, "aud": "microsoft-web", "sub": "microsoft-subject", "email": EMAIL,
            "iat": now, "nbf": now, "exp": now + LIFETIME} | changes


def without(claims, name):
    return {k: v for k, v in claims.items() if k != name}


def signed(claims, pem=KEY, kid="key-1", alg="RS256"):
    return jwt.encode(claims, pem, algorithm=alg, headers={"kid": kid} if kid else None)


@pytest.fixture
def signIn(monkeypatch):
    from api.routers import authentication as routes
    from api.services import providerIdToken

    state = SimpleNamespace(clock=1000.0, requests=0, status=200, body=None, keys=[_published(KEY, "key-1", issuer=MICROSOFT.format("{tenantid}"))])

    class Provider(BaseHTTPRequestHandler):
        def do_GET(self):
            state.requests += 1
            body = state.body if state.body is not None else json.dumps({"keys": state.keys}).encode()
            self.send_response(state.status)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    state.url = f"http://127.0.0.1:{server.server_port}/keys"
    monkeypatch.setattr(providerIdToken, "_KEY_URLS", {"google": state.url, "azure-ad": state.url})
    monkeypatch.setattr(providerIdToken, "_keyCache", {})
    monkeypatch.setattr(providerIdToken, "time", SimpleNamespace(monotonic=lambda: state.clock))
    monkeypatch.setenv("GOOGLE_CLIENT_IDS", "google-web, google-app")
    monkeypatch.setenv("MICROSOFT_CLIENT_IDS", "microsoft-web,microsoft-app")
    monkeypatch.setenv("MICROSOFT_TENANT_ID", OUR_TENANT)

    state.client = FakeClient([{"userId": "user-1", "email": EMAIL, "password": "stored", "onboarded": True,
                                "currentWorkspaceId": "workspace-1", "profileImage": None, "isBanned": False}])
    monkeypatch.setattr(routes, "authenticationService", successfulAuthenticationService(state.client))
    app = FastAPI()
    app.include_router(routes.router, prefix="/auth")
    with TestClient(app) as http:
        def send(token=None, provider="google", email=EMAIL, headers=None, **body):
            if token is not None:
                body["idToken"] = token
            return http.post("/auth/loginWithProvider", json={"email": email, "provider": provider, "sub": "from-request", **body},
                             headers=headers)
        state.send = send
        yield state
    server.shutdown()
    server.server_close()


def _assertRefused(state, response, status):
    assert response.status_code == status
    assert response.json()["detail"]["status"] == status
    assert state.client.rows["Sessions"] == []
    assert len(state.client.rows["Users"]) == 1


@pytest.mark.parametrize("provider, claims", [
    ("google", google()),
    ("google", google(iss="accounts.google.com", aud="google-app")),
    ("azure-ad", microsoft()),
    ("azure-ad", microsoft(aud="microsoft-app")),
])
def test_a_valid_token_signs_in(signIn, provider, claims):
    response = signIn.send(signed(claims), provider)
    assert response.status_code == 200
    assert response.json()["userId"] == "user-1"
    assert [s["email"] for s in signIn.client.rows["Sessions"]] == [EMAIL]


def test_a_new_account_uses_the_tokens_subject(signIn, monkeypatch):
    monkeypatch.setenv("SECRET_KEY", "test-secret")
    response = signIn.send(signed(google(email=OTHER)), email=OTHER, profileImage="https://images.example.test/a.png")
    assert response.status_code == 200
    created = signIn.client.rows["Users"][1]
    assert (created["email"], created["profileImage"]) == (OTHER, "https://images.example.test/a.png")
    assert created["password"] == hashlib.md5(b"google-subjecttest-secret").hexdigest()


def test_a_banned_account_stays_refused(signIn):
    signIn.client.rows["Users"][0]["isBanned"] = True
    response = signIn.send(signed(google()))
    _assertRefused(signIn, response, 403)
    assert response.json()["detail"]["errorCode"] == "ACCOUNT_ACCESS_REVOKED"


def _forged(header, claims, signature=b""):
    pack = lambda raw: base64.urlsafe_b64encode(raw).rstrip(b"=").decode()
    return ".".join([pack(json.dumps(header).encode()), pack(json.dumps(claims).encode()), pack(signature)])


def _publicKeyAsSecret(claims):
    """The classic trick: sign with HS256, using the public key everyone can read as the shared secret."""
    import hmac
    secret = jwk.construct(KEY, "RS256").public_key().to_pem()
    unsigned = _forged({"alg": "HS256", "kid": "key-1"}, claims).rsplit(".", 1)[0]
    return unsigned + "." + base64.urlsafe_b64encode(hmac.new(secret, unsigned.encode(), hashlib.sha256).digest()).rstrip(b"=").decode()


@pytest.mark.parametrize("provider, token", [
    ("google", signed(google(), pem=STRANGER)),
    ("google", signed(google(aud="another-app"))),
    ("google", signed(google(aud=["google-web", "another-app"]))),
    ("google", signed(without(google(), "aud"))),
    ("google", signed(google(iss="https://accounts.example.test"))),
    ("google", signed(without(google(), "iss"))),
    ("google", signed(google(exp=int(time.time()) - 300))),
    ("google", signed(without(google(), "exp"))),
    ("google", signed(google(email_verified=False))),
    ("google", signed(google(email_verified="false"))),
    ("google", signed(without(google(), "email_verified"))),
    ("google", signed(without(google(), "email"))),
    ("google", signed(without(google(), "sub"))),
    ("google", signed(google(), kid="unknown")),
    ("google", signed(google(), kid=None)),
    ("google", signed(google(), alg="RS512")),
    ("google", _forged({"alg": "none", "kid": "key-1"}, google())),
    ("google", _forged({"alg": "RS256", "kid": ["key-1"]}, google())),
    ("google", _publicKeyAsSecret(google())),
    ("google", signed(microsoft())),
    ("google", ""),
    ("google", "not-a-token"),
    ("google", "caf\u00e9.caf\u00e9.caf\u00e9"),
    ("azure-ad", signed(microsoft(), pem=STRANGER)),
    ("azure-ad", signed(microsoft(aud="google-web"))),
    ("azure-ad", signed(microsoft(exp=int(time.time()) - 300))),
    ("azure-ad", signed(microsoft(iss=MICROSOFT.format(OTHER_TENANT)))),
    ("azure-ad", signed(microsoft(tid=OTHER_TENANT))),
    ("azure-ad", signed(microsoft(tid=OTHER_TENANT, xms_edov=True))),
    ("azure-ad", signed(without(microsoft(), "tid"))),
    ("azure-ad", signed(without(microsoft(), "email"))),
    ("azure-ad", signed(google())),
])
def test_a_bad_token_is_refused_and_nothing_is_written(signIn, provider, token):
    _assertRefused(signIn, signIn.send(token, provider), 401)


@pytest.mark.parametrize("email", [OTHER, EMAIL.upper(), ""])
def test_the_requests_email_must_be_the_tokens(signIn, email):
    _assertRefused(signIn, signIn.send(signed(google()), email=email), 403)


@pytest.mark.parametrize("claims, status", [
    ({"xms_edov": True}, 200), ({"xms_edov": "1"}, 200), ({"xms_edov": "true"}, 200),
    ({}, 401), ({"xms_edov": False}, 401), ({"xms_edov": "0"}, 401), ({"xms_edov": "false"}, 401),
])
@pytest.mark.parametrize("setting", ["common", "organizations", "consumers"])
def test_a_shared_tenant_needs_microsofts_word_for_the_email(signIn, monkeypatch, setting, claims, status):
    monkeypatch.setenv("MICROSOFT_TENANT_ID", setting)
    assert signIn.send(signed(microsoft(tid=OTHER_TENANT, **claims)), "azure-ad").status_code == status


def test_a_key_for_personal_accounts_signs_only_for_them(signIn, monkeypatch):
    monkeypatch.setenv("MICROSOFT_TENANT_ID", "common")
    signIn.keys = [_published(KEY, "key-1", issuer=MICROSOFT.format(PERSONAL_TENANT))]
    assert signIn.send(signed(microsoft(tid=PERSONAL_TENANT, xms_edov=True)), "azure-ad").status_code == 200
    assert signIn.send(signed(microsoft(tid=OTHER_TENANT, xms_edov=True)), "azure-ad").status_code == 401


def test_keys_are_reused_and_a_rotated_key_is_picked_up(signIn):
    assert [signIn.send(signed(google())).status_code for _ in range(3)] == [200] * 3
    assert signIn.requests == 1

    signIn.keys = [_published(NEXT_KEY, "key-2")]
    rotated = signed(google(), pem=NEXT_KEY, kid="key-2")
    assert signIn.send(rotated).status_code == 401
    assert signIn.requests == 1, "unknown key IDs must not make a request each"
    signIn.clock += 61
    assert signIn.send(rotated).status_code == 200
    assert signIn.send(signed(google())).status_code == 401, "a key the provider withdrew is not accepted any more"
    assert signIn.requests == 2

    signIn.clock += 3601
    assert signIn.send(rotated).status_code == 200
    assert signIn.requests == 3


@pytest.mark.parametrize("answer", [{"status": 500}, {"status": 302}, {"body": b"<html>"}, {"body": b"{}"}, {"body": b"[]"}, {"stopped": True}])
def test_unreachable_keys_are_a_temporary_error(signIn, monkeypatch, answer):
    from api.services import providerIdToken
    if answer.get("stopped"):
        monkeypatch.setattr(providerIdToken, "_KEY_URLS", {"google": "http://127.0.0.1:1/keys"})
    signIn.status, signIn.body = answer.get("status", 200), answer.get("body")
    response = signIn.send(signed(google()))
    _assertRefused(signIn, response, 503)
    assert response.json()["detail"]["message"] == "Sign-in is temporarily unavailable. Please try again in a moment."

    monkeypatch.setattr(providerIdToken, "_KEY_URLS", {"google": signIn.url})
    signIn.status, signIn.body = 200, None
    assert signIn.send(signed(google())).status_code == 200


@pytest.mark.parametrize("provider, missing", [("google", "GOOGLE_CLIENT_IDS"), ("azure-ad", "MICROSOFT_CLIENT_IDS"), ("azure-ad", "MICROSOFT_TENANT_ID")])
@pytest.mark.parametrize("value", [None, "", " , "])
def test_a_token_is_never_accepted_without_the_settings(signIn, monkeypatch, provider, missing, value):
    if value is None:
        monkeypatch.delenv(missing)
    else:
        monkeypatch.setenv(missing, value)
    token = signed(google() if provider == "google" else microsoft())
    response = signIn.send(token, provider)
    assert signIn.client.rows["Sessions"] == []
    # " , " is a tenant that no token can name, so it is a refusal and not a missing setting.
    assert response.status_code == (401 if (missing, value) == ("MICROSOFT_TENANT_ID", " , ") else 503)


@pytest.mark.parametrize("userAgent, client", [("NubrixAI/42 CFNetwork/1410 Darwin/22", "app"), ("axios/1.7.2", "web")])
@pytest.mark.parametrize("extra", [{}, {"idToken": None}])
def test_without_a_token_sign_in_works_as_before_and_is_logged(signIn, monkeypatch, userAgent, client, extra):
    for name in ("GOOGLE_CLIENT_IDS", "MICROSOFT_CLIENT_IDS", "MICROSOFT_TENANT_ID"):
        monkeypatch.delenv(name)
    from api.routers import authentication as routes
    lines = []
    monkeypatch.setattr(routes, "logger", SimpleNamespace(info=lambda text, *values: lines.append(text.format(*values))))
    response = signIn.send(headers={"User-Agent": userAgent}, **extra)
    assert response.status_code == 200
    assert response.json()["userId"] == "user-1"
    assert signIn.requests == 0
    assert lines == [f"Provider sign-in without an ID token: provider=google, client={client}"]
