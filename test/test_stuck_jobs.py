"""A background job that hangs is stopped, its worker process is replaced, and Slack hears about it."""
import configparser
import re
from types import SimpleNamespace

import pytest
from celery.signals import task_success
from kombu.utils.imports import symbol_by_name

from nubrix.triggers.celery import celeryApp
from nubrix.triggers.tasks import alertReminderTask

# Seconds. Fifty emails that each time out take about 17 minutes. 150 pages can take an hour to read. An import batch
# loads at most eight tables, and an import whose lock ran out after six hours is reported as failed. A review stops
# itself after five minutes.
LIMITS = {"celery": 1800, "celery-scans": 7200, "celery-reviews": 600, "celery-imports": 21600}


def test_every_worker_stops_a_job_that_hangs():
    config = configparser.RawConfigParser()
    config.read("supervisord.conf", encoding="utf-8")
    workers = {
        section.removeprefix("program:"): config[section]["command"]
        for section in config.sections() if " worker " in config[section].get("command", "")
    }
    found = {name: re.search(r" --time-limit=(\d+)\b", command) for name, command in workers.items()}
    assert {name: match and int(match[1]) for name, match in found.items()} == LIMITS


def _stopJob(monkeypatch, name, soft=False):
    task = celeryApp.tasks[name]
    monkeypatch.setattr(type(task), "backend", SimpleNamespace(mark_as_failure=lambda *a, **k: None))
    message = SimpleNamespace(
        headers={"id": "job-1", "task": task.name}, properties={}, delivery_info={}, body=b"", payload=([], {}, {}),
        content_type="application/json", content_encoding="utf-8",
    )

    symbol_by_name(task.Request)(message, app=celeryApp, task=task).on_timeout(soft, 1800)


@pytest.mark.parametrize("soft,expected", [(False, 1), (True, 0)])
def test_a_stopped_job_is_reported_to_slack(monkeypatch, slackAlerts, soft, expected):
    posts, _, _ = slackAlerts

    _stopJob(monkeypatch, "NubrixAI.paymentOperations", soft)

    assert len(posts) == expected
    assert all("*Background jobs*" in post["text"] and "NubrixAI.paymentOperations" in post["text"]
               and "30 minutes" in post["text"] and "<@UOWNER>" in post["text"] for post in posts)


def test_a_scheduled_job_is_reminded_about_until_it_succeeds(monkeypatch, slackAlerts):
    posts, keys, state = slackAlerts
    _stopJob(monkeypatch, "NubrixAI.paymentOperations")

    alertReminderTask.remind()
    assert len(posts) == 1  # not due yet
    keys.clear()
    alertReminderTask.remind()
    assert len(posts) == 2 and posts[1]["thread"] == "ts-1" and "NubrixAI.paymentOperations" in posts[1]["text"]

    task_success.send(sender=celeryApp.tasks["NubrixAI.billingMetrics"], result=None)
    assert len(posts) == 2  # another job's success proves nothing
    task_success.send(sender=celeryApp.tasks["NubrixAI.paymentOperations"], result=None)
    assert "Resolved" in posts[2]["text"] and posts[2]["thread"] == "ts-1" and state["open"] == {}


def test_a_job_that_only_runs_on_request_is_reported_once_without_reminders(monkeypatch, slackAlerts):
    posts, keys, state = slackAlerts
    _stopJob(monkeypatch, "NubrixAI.userErasure")
    keys.clear()

    alertReminderTask.remind()

    assert len(posts) == 1 and state["open"] == {}


def test_reminders_are_checked_every_five_minutes_and_cannot_hold_a_worker():
    entry = next(e for e in celeryApp.conf.beat_schedule.values() if e["task"] == "NubrixAI.alertReminders")
    assert entry["schedule"].minute == set(range(0, 60, 5))
    assert celeryApp.tasks["NubrixAI.alertReminders"].soft_time_limit == 60
