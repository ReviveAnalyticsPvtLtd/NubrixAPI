"""Two beats running at once (overlapping deploys) send each scheduled run once (ISS-066)."""
from datetime import datetime, timedelta, timezone
from threading import Lock
import pytest
import redis
from celery.beat import ScheduleEntry
from celery.schedules import crontab
from nubrix.triggers import beatGuard
from nubrix.triggers.celery import celeryApp


class FakeRedis:
    def __init__(self):
        self.keys, self.lock = {}, Lock()

    def set(self, name, value, nx=False, ex=None):
        assert nx and ex
        with self.lock:
            if name in self.keys:
                return None
            self.keys[name] = (value, ex)
            return True


@pytest.fixture
def beats(monkeypatch, tmp_path):
    client = FakeRedis()
    monkeypatch.setattr(beatGuard, '_client', lambda: client)
    sent = []
    def scheduler(name):
        beat = beatGuard.SingleSendScheduler(app=celeryApp, schedule_filename=str(tmp_path / name), lazy=True)
        beat.apply_async = lambda entry, producer=None, advance=True, **_: sent.append((name, entry.name))
        return beat
    return scheduler('old'), scheduler('new'), sent, client


def entry(name, schedule=crontab(minute='*')):
    return ScheduleEntry(name=name, task='NubrixAI.' + name, schedule=schedule, app=celeryApp)


def at(monkeypatch, *parts):
    monkeypatch.setattr(beatGuard, '_now', lambda: datetime(2026, 12, 17, *parts, tzinfo=timezone.utc))


def test_the_app_uses_the_guarded_scheduler():
    assert celeryApp.conf.beat_scheduler == 'nubrix.triggers.beatGuard:SingleSendScheduler'


def test_every_scheduled_job_is_a_crontab_so_its_runs_fall_on_whole_minutes():
    for definition in celeryApp.conf.beat_schedule.values():
        assert isinstance(definition['schedule'], crontab)


def test_two_beats_send_each_run_once(beats, monkeypatch):
    old, new, sent, _ = beats
    # Both beats wake for 10:01, a few hundred milliseconds apart; then both again for 10:02.
    at(monkeypatch, 10, 1, 0, 200000)
    old.apply_entry(entry('paymentOperations'))
    at(monkeypatch, 10, 1, 0, 600000)
    new.apply_entry(entry('paymentOperations'))
    assert sent == [('old', 'paymentOperations')]
    at(monkeypatch, 10, 2, 0, 100000)
    new.apply_entry(entry('paymentOperations'))
    old.apply_entry(entry('paymentOperations'))
    assert sent == [('old', 'paymentOperations'), ('new', 'paymentOperations')]


def test_different_jobs_in_the_same_minute_are_all_sent(beats, monkeypatch):
    old, new, sent, _ = beats
    at(monkeypatch, 10, 0, 0, 50000)
    old.apply_entry(entry('monthlyRenewal', crontab(minute=0)))
    new.apply_entry(entry('creditReconciliation', crontab(minute=0)))
    new.apply_entry(entry('monthlyRenewal', crontab(minute=0)))
    assert sorted(sent) == [('new', 'creditReconciliation'), ('old', 'monthlyRenewal')]


def test_the_claim_outlives_any_overlap_but_expires(beats, monkeypatch):
    old, _, _, client = beats
    at(monkeypatch, 0, 30, 1, 7)
    old.apply_entry(entry('annualRenewal', crontab(minute=30, hour=0)))
    [(name, (_, ttl))] = client.keys.items()
    assert name == 'celery-beat:sent:annualRenewal:2026-12-17T00:30:00+00:00'
    assert timedelta(minutes=30) <= timedelta(seconds=ttl) <= timedelta(days=1)


def test_redis_down_skips_the_send_and_logs(monkeypatch, beats, caplog):
    old, _, sent, _ = beats
    class Down:
        def set(self, *args, **kwargs):
            raise redis.ConnectionError('Redis unavailable')
    monkeypatch.setattr(beatGuard, '_client', lambda: Down())
    old.apply_entry(entry('paymentOperations'))
    assert sent == [] and 'could not claim' in caplog.text
