"""The shared Slack helper: one thread per problem with reminders and an all-clear; it never raises and never logs the token."""

import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

import utils.slackAlert as slackAlert
from utils.slackAlert import AI_CREDITS, EMAILS, JOBS, PAYMENTS, SlackError, postSlackAlert, resolveSlackAlert

_realPost = slackAlert._post
_realRedisClient = slackAlert._redisClient


@pytest.mark.parametrize("area,label,tag,seconds", [
    (AI_CREDITS, "AI credits", "<@UCREDITS>", 3600),
    (PAYMENTS, "Payments", "<@UOWNER>", 6 * 3600),
    (EMAILS, "Emails", "<@UOWNER>", 6 * 3600),
    (JOBS, "Background jobs", "<@UOWNER>", 6 * 3600),
])
def test_an_alert_names_its_area_and_tags_its_owner(slackAlerts, area, label, tag, seconds):
    posts, keys, _ = slackAlerts

    assert postSlackAlert("probe", area, "hello") is True

    assert posts == [{"text": f":rotating_light: *{label}*: hello {tag}", "thread": None}]
    assert keys == {"alerts:quiet:probe": seconds}


def test_an_alert_without_an_owner_is_posted_untagged(monkeypatch, slackAlerts):
    posts, _, _ = slackAlerts
    monkeypatch.delenv("SLACK_ALERT_TAG")

    postSlackAlert("probe", EMAILS, "hello")

    assert posts[0]["text"] == ":rotating_light: *Emails*: hello"


def test_reminders_and_the_all_clear_go_to_the_first_message_thread(slackAlerts):
    posts, keys, _ = slackAlerts

    postSlackAlert("probe", EMAILS, "2 failed")
    assert postSlackAlert("probe", EMAILS, "2 failed") is False  # not due yet
    for text in ("3 failed", "4 failed"):
        keys.clear()
        assert postSlackAlert("probe", EMAILS, text) is True
    resolveSlackAlert("probe")
    resolveSlackAlert("probe")  # already closed

    assert [post["thread"] for post in posts] == [None, "ts-1", "ts-1", "ts-1"]
    assert "Still not fixed" in posts[1]["text"] and "3 failed" in posts[1]["text"] and "<@UOWNER>" in posts[1]["text"]
    assert "Resolved" in posts[3]["text"]


def test_a_problem_that_is_soon_back_continues_its_thread_at_once(slackAlerts):
    posts, keys, state = slackAlerts

    postSlackAlert("probe", EMAILS, "hello")
    resolveSlackAlert("probe")
    postSlackAlert("probe", EMAILS, "hello again")

    assert posts[2] == {"text": ":rotating_light: It is back. hello again <@UOWNER>", "thread": "ts-1"}
    keys.clear()
    postSlackAlert("probe", EMAILS, "hello again")
    resolveSlackAlert("probe")
    assert [post["thread"] for post in posts[3:]] == ["ts-1", "ts-1"] and state["open"] == {}


def test_a_problem_that_is_back_much_later_starts_a_new_thread(slackAlerts):
    posts, keys, _ = slackAlerts

    postSlackAlert("probe", EMAILS, "hello")
    resolveSlackAlert("probe")
    keys.clear()
    postSlackAlert("probe", EMAILS, "hello again")

    assert posts[2]["thread"] is None and "*Emails*" in posts[2]["text"]


def test_two_processes_that_see_the_recovery_post_one_all_clear(monkeypatch, slackAlerts):
    posts, _, _ = slackAlerts
    postSlackAlert("probe", EMAILS, "hello")
    fakePost = slackAlert._post

    def postWhileAnotherProcessResolves(text, thread=None):
        monkeypatch.setattr(slackAlert, "_post", fakePost)
        resolveSlackAlert("probe")
        return fakePost(text, thread)

    monkeypatch.setattr(slackAlert, "_post", postWhileAnotherProcessResolves)
    resolveSlackAlert("probe")

    assert len(posts) == 2


def test_resolving_a_problem_that_is_not_open_posts_nothing(slackAlerts):
    posts, _, _ = slackAlerts
    resolveSlackAlert("probe")
    assert posts == []


def test_an_all_clear_that_fails_to_post_is_tried_again_after_five_minutes(slackAlerts):
    posts, keys, state = slackAlerts
    postSlackAlert("probe", EMAILS, "hello")
    state["errors"] = [OSError("no route")]

    resolveSlackAlert("probe")
    resolveSlackAlert("probe")
    assert len(posts) == 2 and keys["alerts:quiet:resolved:probe"] == 300
    keys.clear()
    resolveSlackAlert("probe")

    assert ["Resolved" in post["text"] for post in posts] == [False, True, True]
    assert posts[2]["thread"] == "ts-1" and state["open"] == {}


def test_a_one_off_alert_has_no_reminder_thread(slackAlerts):
    posts, keys, state = slackAlerts

    postSlackAlert("probe", JOBS, "hello", keepOpen=False)
    keys.clear()
    postSlackAlert("probe", JOBS, "hello", keepOpen=False)

    assert state["open"] == {} and [post["thread"] for post in posts] == [None, None]


def test_failed_post_retries_after_five_minutes_not_at_once(slackAlerts):
    posts, keys, state = slackAlerts
    state["errors"] = [SlackError("not_in_channel")]

    assert postSlackAlert("probe", AI_CREDITS, "hello") is False
    assert keys == {"alerts:quiet:probe": 300} and state["open"] == {}
    assert postSlackAlert("probe", AI_CREDITS, "hello") is False
    assert len(posts) == 1

    keys.clear()  # the 5-minute key expired
    assert postSlackAlert("probe", AI_CREDITS, "hello") is True
    assert len(posts) == 2 and keys == {"alerts:quiet:probe": 3600}


def test_failed_post_retries_after_five_minutes_when_redis_is_down(monkeypatch, slackAlerts):
    posts, _, state = slackAlerts
    state["brokenRedis"], state["errors"] = True, [SlackError("ratelimited")]
    clock = [1000.0]
    monkeypatch.setattr(slackAlert, "time", type("Clock", (), {"monotonic": staticmethod(lambda: clock[0])}))

    assert postSlackAlert("probe", AI_CREDITS, "hello") is False
    clock[0] += 299
    assert postSlackAlert("probe", AI_CREDITS, "hello") is False
    clock[0] += 1
    assert postSlackAlert("probe", AI_CREDITS, "hello") is True
    clock[0] += 3599
    assert postSlackAlert("probe", AI_CREDITS, "hello") is False
    assert len(posts) == 2
    resolveSlackAlert("probe")  # must not raise


@pytest.mark.parametrize("missing", ["SLACK_ALERT_BOT_TOKEN", "SLACK_ALERT_CHANNEL"])
def test_without_token_or_channel_nothing_is_posted(monkeypatch, slackAlerts, missing):
    posts, keys, _ = slackAlerts
    monkeypatch.delenv(missing)

    assert postSlackAlert("probe", EMAILS, "hello") is False
    assert posts == [] and keys == {}


@pytest.fixture
def slackServer(monkeypatch, slackAlerts):
    """The real `_post` against a local stand-in for Slack. Returns (requests, answers)."""
    received, answers = [], []

    class Slack(BaseHTTPRequestHandler):
        def do_POST(self):
            received.append((self.headers["Authorization"], json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
            status, body = answers.pop(0)
            self.send_response(status)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Slack)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(slackAlert, "_post", _realPost)
    monkeypatch.setattr(slackAlert, "_SLACK_URL", f"http://127.0.0.1:{server.server_address[1]}/api/chat.postMessage")
    monkeypatch.setenv("SLACK_ALERT_BOT_TOKEN", " xoxb-SECRETPART\n")
    yield received, answers
    server.shutdown()
    server.server_close()


def test_real_post_sends_the_thread_and_logs_no_token(slackServer, slackAlerts, caplog):
    received, answers = slackServer
    _, keys, _ = slackAlerts
    answers += [(200, b'{"ok": true, "ts": "17.5"}'), (200, b'{"ok": true, "ts": "18.5"}')]
    caplog.set_level(logging.DEBUG)

    assert postSlackAlert("probe", EMAILS, "hello") is True
    keys.clear()
    assert postSlackAlert("probe", EMAILS, "hello") is True

    assert [auth for auth, _ in received] == ["Bearer xoxb-SECRETPART"] * 2
    assert received[0][1] == {"channel": "C0TEST", "text": ":rotating_light: *Emails*: hello <@UOWNER>"}
    assert received[1][1]["thread_ts"] == "17.5"
    assert not [record for record in caplog.records if "SECRETPART" in record.getMessage()]


@pytest.mark.parametrize("answer", [
    (200, b'{"ok": false, "error": "invalid_auth"}'), (429, b'{"ok": false, "error": "ratelimited"}'), (502, b"<html>"),
])
def test_real_post_that_slack_refuses_is_retried_soon(slackServer, slackAlerts, answer):
    _, answers = slackServer
    _, keys, state = slackAlerts
    answers.append(answer)

    assert postSlackAlert("probe", EMAILS, "hello") is False
    assert keys == {"alerts:quiet:probe": slackAlert.RETRY_AFTER_FAILURE_SECONDS} and state["open"] == {}


def test_redis_down_costs_one_connection_attempt(monkeypatch, slackAlerts):
    import socket

    import redis.connection
    attempts = []

    def refuse(self):  # an unreachable host times out; redis-py retries timeouts by default
        attempts.append(1)
        raise socket.timeout("timed out")

    monkeypatch.setattr(slackAlert, "_redisClient", _realRedisClient)
    monkeypatch.setattr(redis.connection.Connection, "_connect", refuse)

    assert slackAlert._claimAlert("probe", 60) is True
    assert len(attempts) == 1
