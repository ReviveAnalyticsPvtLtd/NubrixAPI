"""POST /auth/onboarding saves to the signed-in account, whatever email the request carries."""
import datetime
import os

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from jose import jwt

from test.test_user_access_enforcement import FakeClient, authenticationService

ALICE = {"userId": "user-alice", "email": "alice@example.test"}
BOB = {"userId": "user-bob", "email": "bob@example.test"}
ANSWERS = {"usage": "BI", "fullName": "Alice", "role": "Analyst", "companyName": "Acme", "industryType": "Retail",
           "companySize": "50-200", "country": "India", "goals": "Dashboards", "source": "Search"}


@pytest.fixture
def onboard(monkeypatch):
    from api import commons
    from api.routers import authentication as routes
    token = jwt.encode({**ALICE, "exp": datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=1)},
                       os.environ["SECRET_KEY"], "HS256")
    client = FakeClient([{**ALICE, "onboarded": False}, {**BOB, "onboarded": False}])
    client.rows["Sessions"] = [{**ALICE, "accessToken": token}]
    monkeypatch.setattr(commons, "client", client)
    monkeypatch.setattr(routes, "authenticationService", authenticationService(client))
    app = FastAPI()
    app.include_router(routes.router, prefix="/auth")
    with TestClient(app) as http:
        def send(body, bearer=token):
            response = http.post("/auth/onboarding", json=body, headers={"Authorization": f"Bearer {bearer}"} if bearer else {})
            return response, {row["userId"]: row for row in client.rows["Users"]}
        yield send


@pytest.mark.parametrize("extra", [{"email": BOB["email"]}, {"email": ALICE["email"]}, {"email": None}, {}])
def test_only_the_signed_in_account_is_changed(onboard, extra):
    response, users = onboard({**ANSWERS, **extra})
    assert response.status_code == 200
    assert response.json() == {"status": "SUCCESS", "message": "User onboarded successfully."}
    assert users["user-alice"] == {**ALICE, **ANSWERS, "onboarded": 1}
    assert users["user-bob"] == {**BOB, "onboarded": False}


@pytest.mark.parametrize("bearer", [None, "not-a-session"])
def test_onboarding_needs_a_session(onboard, bearer):
    response, users = onboard({**ANSWERS, "email": BOB["email"]}, bearer)
    assert response.status_code in (401, 403)
    assert not any(user["onboarded"] for user in users.values())
