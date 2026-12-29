"""A background job that hangs is stopped, its worker process is replaced, and Slack hears about it."""
import configparser
import re
from types import SimpleNamespace

import pytest
from kombu.utils.imports import symbol_by_name

from nubrix.triggers.celery import celeryApp
from utils import slackAlert

# Seconds. The main queue's jobs take seconds. 150 pages can take an hour to read. An import that wrote nothing for
# six hours is already reported as failed (importJobs._LOCK_SECONDS).
LIMITS = {"celery": 900, "celery-scans": 7200, "celery-imports": 21600}


def test_every_worker_stops_a_job_that_hangs():
    config = configparser.RawConfigParser()
    config.read("supervisord.conf", encoding="utf-8")
    workers = {
        section.removeprefix("program:"): config[section]["command"]
        for section in config.sections() if " worker " in config[section].get("command", "")
    }
    found = {name: re.search(r" --time-limit=(\d+)\b", command) for name, command in workers.items()}
    assert {name: match and int(match[1]) for name, match in found.items()} == LIMITS


@pytest.mark.parametrize("soft,posts", [(False, 1), (True, 0)])
def test_a_stopped_job_is_reported_to_slack(monkeypatch, soft, posts):
    posted = []
    monkeypatch.setenv("SLACK_ALERT_WEBHOOK_URL", "https://hooks.example.test/x")
    monkeypatch.setattr(slackAlert, "_claimAlert", lambda name, seconds: True)
    monkeypatch.setattr(slackAlert, "_post", lambda webhook, text: posted.append(text) or 200)
    task = celeryApp.tasks["NubrixAI.paymentOperations"]
    monkeypatch.setattr(type(task), "backend", SimpleNamespace(mark_as_failure=lambda *a, **k: None))
    message = SimpleNamespace(
        headers={"id": "job-1", "task": task.name}, properties={}, delivery_info={}, body=b"", payload=([], {}, {}),
        content_type="application/json", content_encoding="utf-8",
    )

    symbol_by_name(task.Request)(message, app=celeryApp, task=task).on_timeout(soft, 900)

    assert len(posted) == posts
    assert all("NubrixAI.paymentOperations" in text and "15 minutes" in text for text in posted)
