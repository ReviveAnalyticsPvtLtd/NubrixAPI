"""A model call that fails because the Gemini prepaid credits ran out posts one Slack alert an hour (ISS-025)."""

import asyncio

import pytest
from google.genai.errors import ClientError

import utils.slackAlert as slackAlert
from utils.llm import getGenaiLlm

WEBHOOK = "https://hooks.slack.test/services/T0/B0/x"  # the slackAlerts fixture in conftest.py sets this


def _clientError(code, status, message):
    return ClientError(code, {"error": {"code": code, "message": message, "status": status}})


DEPLETED_429 = _clientError(
    429, "RESOURCE_EXHAUSTED",
    "Your prepayment credits are depleted. Please go to AI Studio to manage your project and billing.",
)
DEPLETED_402 = _clientError(402, "RESOURCE_EXHAUSTED", "Your prepayment credits are depleted.")
RATE_LIMITED = _clientError(429, "RESOURCE_EXHAUSTED", "Resource has been exhausted (e.g. check quota).")


def _failingModel(monkeypatch, error, name):
    llm = getGenaiLlm(f"gemini-alert-test-{name}")

    def generate(**kwargs):
        raise error

    monkeypatch.setattr(llm.client.models, "generate_content", generate)
    return llm


@pytest.mark.parametrize("error", [DEPLETED_429, DEPLETED_402], ids=["429", "402"])
def test_depleted_credits_post_one_alert(monkeypatch, slackAlerts, error):
    posts, keys, _ = slackAlerts
    llm = _failingModel(monkeypatch, error, f"depleted-{error.code}")

    with pytest.raises(Exception, match="prepayment credits are depleted"):
        llm.invoke("hi")

    assert len(posts) == 1
    url, body = posts[0]
    assert url == WEBHOOK
    assert "credits are depleted" in body["text"]
    assert keys == {"alerts:geminiCreditsDepleted": 3600}


def test_second_failure_within_the_hour_posts_nothing(monkeypatch, slackAlerts):
    posts, _, _ = slackAlerts
    llm = _failingModel(monkeypatch, DEPLETED_429, "repeat")

    for _ in range(3):
        with pytest.raises(Exception):
            llm.invoke("hi")

    assert len(posts) == 1


def test_async_calls_alert_too(monkeypatch, slackAlerts):
    posts, _, _ = slackAlerts
    llm = getGenaiLlm("gemini-alert-test-async")

    async def generate(**kwargs):
        raise DEPLETED_429

    monkeypatch.setattr(llm.client.aio.models, "generate_content", generate)

    with pytest.raises(Exception):
        asyncio.run(llm.ainvoke("hi"))

    assert len(posts) == 1


def test_other_failures_post_nothing(monkeypatch, slackAlerts):
    posts, _, _ = slackAlerts
    llm = _failingModel(monkeypatch, RATE_LIMITED, "ratelimit")

    with pytest.raises(Exception):
        llm.invoke("hi")

    assert posts == []


def test_no_webhook_posts_nothing(monkeypatch, slackAlerts):
    posts, _, _ = slackAlerts
    monkeypatch.delenv("SLACK_ALERT_WEBHOOK_URL")
    llm = _failingModel(monkeypatch, DEPLETED_429, "nowebhook")

    with pytest.raises(Exception, match="prepayment credits are depleted"):
        llm.invoke("hi")

    assert posts == []


def test_redis_down_still_alerts_once_per_process(monkeypatch, slackAlerts):
    posts, _, state = slackAlerts
    state["brokenRedis"] = True
    llm = _failingModel(monkeypatch, DEPLETED_429, "redisdown")

    for _ in range(2):
        with pytest.raises(Exception):
            llm.invoke("hi")

    assert len(posts) == 1


def test_a_failing_webhook_keeps_the_original_error(monkeypatch, slackAlerts):
    def brokenPost(url, text):
        raise OSError("no route")

    monkeypatch.setattr(slackAlert, "_post", brokenPost)
    llm = _failingModel(monkeypatch, DEPLETED_429, "brokenwebhook")

    with pytest.raises(Exception, match="prepayment credits are depleted"):
        llm.invoke("hi")
