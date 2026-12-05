"""A model call that fails because the Gemini prepaid credits ran out posts one Slack alert an hour (ISS-025)."""

import asyncio

import pytest
import redis
from google.genai.errors import ClientError

import utils.creditsAlert as creditsAlert
from utils.llm import getGenaiLlm

WEBHOOK = "https://hooks.slack.test/services/T0/B0/x"


def _clientError(code, status, message):
    return ClientError(code, {"error": {"code": code, "message": message, "status": status}})


DEPLETED_429 = _clientError(
    429, "RESOURCE_EXHAUSTED",
    "Your prepayment credits are depleted. Please go to AI Studio to manage your project and billing.",
)
DEPLETED_402 = _clientError(402, "RESOURCE_EXHAUSTED", "Your prepayment credits are depleted.")
RATE_LIMITED = _clientError(429, "RESOURCE_EXHAUSTED", "Resource has been exhausted (e.g. check quota).")


class _FakeRedis:
    def __init__(self, keys, broken=False):
        self.keys, self.broken = keys, broken

    def set(self, key, value, nx=False, ex=None):
        if self.broken:
            raise redis.ConnectionError("down")
        if nx and key in self.keys:
            return None
        self.keys[key] = ex
        return True

    def close(self):
        pass


@pytest.fixture
def alerts(monkeypatch):
    posts, keys = [], {}
    state = {"brokenRedis": False}

    def fakePost(url, json, timeout):
        posts.append((url, json))
        return type("Response", (), {"status_code": 200, "text": "ok"})()

    monkeypatch.setenv("SLACK_ALERT_WEBHOOK_URL", WEBHOOK)
    monkeypatch.setattr(creditsAlert.httpx, "post", fakePost)
    monkeypatch.setattr(creditsAlert, "_redisClient", lambda: _FakeRedis(keys, state["brokenRedis"]))
    monkeypatch.setattr(creditsAlert, "_lastLocalAlert", None)
    return posts, keys, state


def _failingModel(monkeypatch, error, name):
    llm = getGenaiLlm(f"gemini-alert-test-{name}")

    def generate(**kwargs):
        raise error

    monkeypatch.setattr(llm.client.models, "generate_content", generate)
    return llm


@pytest.mark.parametrize("error", [DEPLETED_429, DEPLETED_402], ids=["429", "402"])
def test_depleted_credits_post_one_alert(monkeypatch, alerts, error):
    posts, keys, _ = alerts
    llm = _failingModel(monkeypatch, error, f"depleted-{error.code}")

    with pytest.raises(Exception, match="prepayment credits are depleted"):
        llm.invoke("hi")

    assert len(posts) == 1
    url, body = posts[0]
    assert url == WEBHOOK
    assert "credits are depleted" in body["text"]
    assert keys == {creditsAlert.ALERT_KEY: 3600}


def test_second_failure_within_the_hour_posts_nothing(monkeypatch, alerts):
    posts, _, _ = alerts
    llm = _failingModel(monkeypatch, DEPLETED_429, "repeat")

    for _ in range(3):
        with pytest.raises(Exception):
            llm.invoke("hi")

    assert len(posts) == 1


def test_async_calls_alert_too(monkeypatch, alerts):
    posts, _, _ = alerts
    llm = getGenaiLlm("gemini-alert-test-async")

    async def generate(**kwargs):
        raise DEPLETED_429

    monkeypatch.setattr(llm.client.aio.models, "generate_content", generate)

    with pytest.raises(Exception):
        asyncio.run(llm.ainvoke("hi"))

    assert len(posts) == 1


def test_other_failures_post_nothing(monkeypatch, alerts):
    posts, _, _ = alerts
    llm = _failingModel(monkeypatch, RATE_LIMITED, "ratelimit")

    with pytest.raises(Exception):
        llm.invoke("hi")

    assert posts == []


def test_no_webhook_posts_nothing(monkeypatch, alerts):
    posts, _, _ = alerts
    monkeypatch.delenv("SLACK_ALERT_WEBHOOK_URL")
    llm = _failingModel(monkeypatch, DEPLETED_429, "nowebhook")

    with pytest.raises(Exception, match="prepayment credits are depleted"):
        llm.invoke("hi")

    assert posts == []


def test_redis_down_still_alerts_once_per_process(monkeypatch, alerts):
    posts, _, state = alerts
    state["brokenRedis"] = True
    llm = _failingModel(monkeypatch, DEPLETED_429, "redisdown")

    for _ in range(2):
        with pytest.raises(Exception):
            llm.invoke("hi")

    assert len(posts) == 1


def test_a_failing_webhook_keeps_the_original_error(monkeypatch, alerts):
    def brokenPost(url, json, timeout):
        raise creditsAlert.httpx.ConnectError("no route")

    monkeypatch.setattr(creditsAlert.httpx, "post", brokenPost)
    llm = _failingModel(monkeypatch, DEPLETED_429, "brokenwebhook")

    with pytest.raises(Exception, match="prepayment credits are depleted"):
        llm.invoke("hi")
