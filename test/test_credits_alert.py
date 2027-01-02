"""A model call that fails because the Gemini prepaid credits ran out posts one Slack alert an hour (ISS-025)."""

import asyncio

import pytest
from google.genai.errors import ClientError
from google.genai.types import GenerateContentResponse

import utils.slackAlert as slackAlert
from nubrix.utils import getConfig
from utils.llm import getGenaiLlm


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
    assert "*AI credits*" in posts[0]["text"] and "credits are depleted" in posts[0]["text"]
    assert "<@UCREDITS>" in posts[0]["text"]
    assert keys == {"alerts:quiet:geminiCreditsDepleted": 3600}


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


def test_no_bot_token_posts_nothing(monkeypatch, slackAlerts):
    posts, _, _ = slackAlerts
    monkeypatch.delenv("SLACK_ALERT_BOT_TOKEN")
    llm = _failingModel(monkeypatch, DEPLETED_429, "notoken")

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


def test_a_failing_slack_post_keeps_the_original_error(monkeypatch, slackAlerts):
    def brokenPost(text, thread=None):
        raise OSError("no route")

    monkeypatch.setattr(slackAlert, "_post", brokenPost)
    llm = _failingModel(monkeypatch, DEPLETED_429, "brokenslack")

    with pytest.raises(Exception, match="prepayment credits are depleted"):
        llm.invoke("hi")


def _reminderRun(monkeypatch, outcome):
    from nubrix.triggers.tasks import alertReminderTask

    llm = getGenaiLlm(getConfig("config.ini").get("METADATAGENERATOR", "model"))
    calls = []

    def generate(**kwargs):
        calls.append(1)
        if isinstance(outcome, Exception):
            raise outcome
        return GenerateContentResponse.model_validate(
            {"candidates": [{"content": {"role": "model", "parts": [{"text": "OK"}]}, "finishReason": "STOP"}]})

    monkeypatch.setattr(llm.client.models, "generate_content", generate)
    alertReminderTask.remind()
    return calls


def _openCreditsAlert(monkeypatch, name):
    with pytest.raises(Exception):
        _failingModel(monkeypatch, DEPLETED_429, name).invoke("hi")


def test_credits_still_depleted_get_a_reminder_without_any_user_call(monkeypatch, slackAlerts):
    posts, keys, _ = slackAlerts
    _openCreditsAlert(monkeypatch, "reminder")

    _reminderRun(monkeypatch, DEPLETED_429)
    assert len(posts) == 1  # the hour has not passed
    keys.clear()
    _reminderRun(monkeypatch, DEPLETED_429)

    assert len(posts) == 2 and posts[1]["thread"] == "ts-1" and "<@UCREDITS>" in posts[1]["text"]


def test_credits_that_work_again_are_reported_resolved(monkeypatch, slackAlerts):
    posts, _, state = slackAlerts
    _openCreditsAlert(monkeypatch, "resolved")

    _reminderRun(monkeypatch, None)

    assert "Resolved" in posts[1]["text"] and posts[1]["thread"] == "ts-1" and state["open"] == {}


def test_another_model_error_leaves_the_credits_alert_open(monkeypatch, slackAlerts):
    posts, _, state = slackAlerts
    _openCreditsAlert(monkeypatch, "othererror")

    _reminderRun(monkeypatch, RATE_LIMITED)

    assert len(posts) == 1 and list(state["open"]) == ["geminiCreditsDepleted"]


def test_no_open_credits_alert_means_no_model_call(monkeypatch, slackAlerts):
    assert _reminderRun(monkeypatch, None) == []


def test_the_test_call_asks_gemini_once(monkeypatch, slackAlerts):
    """The client retries a 429 six times by default, which holds a worker for half a minute."""
    import httpx

    calls = []

    def answer(self, request, **kwargs):
        calls.append(1)
        return httpx.Response(429, request=request, json={"error": {
            "code": 429, "status": "RESOURCE_EXHAUSTED", "message": "Your prepayment credits are depleted."}})

    _openCreditsAlert(monkeypatch, "oneCall")
    monkeypatch.setattr(httpx.Client, "send", answer)
    from nubrix.triggers.tasks import alertReminderTask
    from utils import llm
    monkeypatch.setattr(llm, "_LLM_CACHE", {})
    monkeypatch.setenv("GEMINI_API_KEY", "test-only")

    alertReminderTask.remind()

    assert len(calls) == 1
