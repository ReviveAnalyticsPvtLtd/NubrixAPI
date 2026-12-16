"""The page insight routes run their (blocking, lock-waiting) service off the event loop and map errors as before."""

import asyncio
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.routers import utils as utilsRouter
from utils.dashboardLock import DashboardBusyError

INSIGHTS_BODY = {"projectId": "p1", "pageId": "pg"}
STATUS_BODY = {"projectId": "p1", "insightId": "i1", "status": "accepted"}


@pytest.fixture
def client(monkeypatch):
    app = FastAPI()
    app.include_router(utilsRouter.router)
    user = SimpleNamespace(userId="u1")
    for route in app.routes:
        for dependency in getattr(getattr(route, "dependant", None), "dependencies", []):
            app.dependency_overrides[dependency.call] = lambda: user
    monkeypatch.setattr(utilsRouter, "requireProjectOwner", lambda projectId, user: None)
    return TestClient(app)


def _onLoop() -> bool:
    try:
        asyncio.get_running_loop()
        return True
    except RuntimeError:
        return False


def test_getInsightsFromImageRunsOffTheEventLoop(client, monkeypatch):
    seen = {}

    def getInsightsFromImage(imageToInsights, userId):
        seen["onLoop"] = _onLoop()
        return {"insights": []}

    monkeypatch.setattr(utilsRouter.utilityService, "getInsightsFromImage", getInsightsFromImage)

    response = client.post("/getInsightsFromImage", json=INSIGHTS_BODY)

    assert response.status_code == 200 and response.json() == {"insights": []}
    assert seen["onLoop"] is False


def test_updateDashboardInsightStatusRunsOffTheEventLoop(client, monkeypatch):
    seen = {}

    def updateDashboardInsightStatus(projectId, insightId, status):
        seen["onLoop"] = _onLoop()
        return {"id": insightId, "status": status}

    monkeypatch.setattr(utilsRouter.utilityService, "updateDashboardInsightStatus", updateDashboardInsightStatus)

    response = client.patch("/updateDashboardInsightStatus", json=STATUS_BODY)

    assert response.status_code == 200 and response.json() == {"insight": {"id": "i1", "status": "accepted"}}
    assert seen["onLoop"] is False


@pytest.mark.parametrize("method,path,body,service", [
    ("post", "/getInsightsFromImage", INSIGHTS_BODY, "getInsightsFromImage"),
    ("patch", "/updateDashboardInsightStatus", STATUS_BODY, "updateDashboardInsightStatus"),
])
def test_aBusyLockStillAnswers503WithItsMessage(client, monkeypatch, method, path, body, service):
    def busy(**_):
        raise DashboardBusyError(TimeoutError("held"), "These insights are being saved. Please try again in a moment.")

    monkeypatch.setattr(utilsRouter.utilityService, service, busy)

    response = getattr(client, method)(path, json=body)

    assert response.status_code == 503
    assert response.json()["detail"]["message"] == "These insights are being saved. Please try again in a moment."
