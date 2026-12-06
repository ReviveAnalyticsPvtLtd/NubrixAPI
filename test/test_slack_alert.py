"""The shared Slack helper: never raises, never logs the webhook URL, retries after a failed post, and stays fast when Redis is down."""

import json
import logging
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import utils.slackAlert as slackAlert

_realPost = slackAlert._post
_realRedisClient = slackAlert._redisClient


def test_bad_webhook_value_returns_false_and_frees_the_alert(monkeypatch, slackAlerts):
    _, keys, _ = slackAlerts
    monkeypatch.setattr(slackAlert, "_post", _realPost)
    monkeypatch.setenv("SLACK_ALERT_WEBHOOK_URL", "not a url")

    assert slackAlert.postSlackAlert("probe", "hello", 60) is False
    assert keys == {}


def test_failed_post_lets_the_next_attempt_post(slackAlerts):
    posts, keys, state = slackAlerts
    state["statuses"] = [500]

    assert slackAlert.postSlackAlert("probe", "hello", 60) is False
    assert keys == {}
    assert slackAlert.postSlackAlert("probe", "hello", 60) is True
    assert len(posts) == 2 and keys == {"alerts:probe": 60}


def test_failed_post_frees_the_alert_when_redis_is_down(slackAlerts):
    posts, _, state = slackAlerts
    state["brokenRedis"], state["statuses"] = True, [500]

    assert slackAlert.postSlackAlert("probe", "hello", 60) is False
    assert slackAlert.postSlackAlert("probe", "hello", 60) is True
    assert slackAlert.postSlackAlert("probe", "hello", 60) is False
    assert len(posts) == 2


def test_surrounding_whitespace_in_the_variable_is_ignored(monkeypatch, slackAlerts):
    posts, _, _ = slackAlerts
    monkeypatch.setenv("SLACK_ALERT_WEBHOOK_URL", "  https://hooks.slack.test/services/T0/B0/x\n")

    assert slackAlert.postSlackAlert("probe", "hello", 60) is True
    assert posts[0][0] == "https://hooks.slack.test/services/T0/B0/x"


def test_real_post_sends_slack_json_and_logs_no_url(monkeypatch, slackAlerts, caplog):
    received = []

    class Hook(BaseHTTPRequestHandler):
        def do_POST(self):
            received.append((self.headers["Content-Type"], json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Hook)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/services/T0/B0/SECRETPART"
    monkeypatch.setattr(slackAlert, "_post", _realPost)
    monkeypatch.setenv("SLACK_ALERT_WEBHOOK_URL", url)
    caplog.set_level(logging.DEBUG)
    try:
        assert slackAlert.postSlackAlert("probe", "hello", 60) is True
    finally:
        server.shutdown()

    assert received == [("application/json", {"text": "hello"})]
    assert not [r for r in caplog.records if "SECRETPART" in r.getMessage()]


def test_redis_down_costs_one_attempt_not_retries(monkeypatch, slackAlerts):
    # conftest points Redis at 127.0.0.1:1, where nothing listens.
    monkeypatch.setattr(slackAlert, "_redisClient", _realRedisClient)

    started = time.monotonic()
    assert slackAlert._claimAlert("probe", 60) is True
    assert time.monotonic() - started < 6
