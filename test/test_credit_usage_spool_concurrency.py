"""Measured usage kept while SQL is down lives in Redis: write-once, settled then deleted (ISS-066)."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Lock
from types import SimpleNamespace
import json
import logging
import pytest
import redis
from api.services.billing.manualBillingContracts import CreditOperationContext
from api.services.credits import creditUsageSpool as spool
from test.test_manual_billing_runtime import NOW


class FakeRedis:
    """Just the hash commands the spool uses; one lock makes each command atomic like Redis."""
    def __init__(self, barrier=None):
        self.hashes, self.lock, self.barrier = {}, Lock(), barrier

    def hsetnx(self, name, key, value):
        if self.barrier:
            self.barrier.wait(timeout=5)
        with self.lock:
            fields = self.hashes.setdefault(name, {})
            if key in fields:
                return False
            fields[key] = value
            return True

    def hget(self, name, key):
        return self.hashes.get(name, {}).get(key)

    def hkeys(self, name):
        return list(self.hashes.get(name, {}))

    def hgetall(self, name):
        return dict(self.hashes.get(name, {}))

    def hdel(self, name, key):
        return int(self.hashes.get(name, {}).pop(key, None) is not None)


def context(operation='operation'):
    return CreditOperationContext('user', 'life', 'period', operation, 'speech', operation, NOW, 'sub', 'monthly_prepaid', 1000)


@pytest.fixture
def fake(monkeypatch, tmp_path):
    client = FakeRedis()
    monkeypatch.setattr(spool, '_client', lambda: client)
    monkeypatch.setenv('CREDIT_USAGE_SPOOL_DIR', str(tmp_path / 'old-volume-spool'))
    return client


class Repository:
    """Settles like ManualCreditRepository, recording what it was asked to settle."""
    def __init__(self, failing=()):
        self.settled, self.failing = [], set(failing)
    _context = staticmethod(lambda data: SimpleNamespace(operationId=data['operationId']))
    def reportUsage(self, context, tokens, runId):
        if context.operationId in self.failing:
            raise RuntimeError('SQL unavailable')
    def settle(self, context, tokens, runId):
        self.settled.append((context.operationId, tokens, runId))


def test_concurrent_conflicting_measurements_cannot_overwrite_each_other(monkeypatch):
    client = FakeRedis(Barrier(2))
    monkeypatch.setattr(spool, '_client', lambda: client)
    def retain(tokens):
        try:
            spool.retainUsage(context(), tokens, 'run')
            return 'ok'
        except ValueError as error:
            assert str(error) == 'CREDIT_USAGE_IDENTITY_CONFLICT'
            return 'conflict'
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(retain, [100, 200]))
    assert sorted(results) == ['conflict', 'ok']
    [entry] = client.hgetall(spool.SPOOL_KEY).values()
    assert json.loads(entry)['usage']['tokensUsed'] in (100, 200)


def test_the_same_measurement_spooled_twice_is_kept_once(fake):
    spool.retainUsage(context(), 100, 'run')
    spool.retainUsage(context(), 100, 'run')
    assert len(fake.hkeys(spool.SPOOL_KEY)) == 1
    assert spool.recoverSpooledUsage(Repository()) == {'settled': 1, 'errors': 0}


def test_recovery_settles_then_deletes_and_keeps_what_still_fails(fake):
    spool.retainUsage(context('ok'), 100, 'run-ok')
    spool.retainUsage(context('down'), 200, 'run-down')
    repository = Repository(failing={'down'})
    assert spool.recoverSpooledUsage(repository) == {'settled': 1, 'errors': 1}
    assert repository.settled == [('ok', 100, 'run-ok')]
    [left] = fake.hgetall(spool.SPOOL_KEY).values()
    assert json.loads(left)['usage']['operationId'] == 'down'
    repository.failing.clear()
    assert spool.recoverSpooledUsage(repository) == {'settled': 1, 'errors': 0}
    assert fake.hkeys(spool.SPOOL_KEY) == []


def test_files_left_on_the_old_volume_move_to_redis_once(fake, tmp_path):
    directory = tmp_path / 'old-volume-spool'
    directory.mkdir()
    measurement = {**spool._usage(context('from-file'), 300, 'run-file')}
    (directory / (spool._key(context('from-file'), 'run-file') + '.json')).write_text(json.dumps(measurement), encoding='utf-8')
    (directory / 'broken.json').write_text('{not json', encoding='utf-8')
    repository = Repository()
    assert spool.recoverSpooledUsage(repository) == {'settled': 1, 'errors': 1}
    assert repository.settled == [('from-file', 300, 'run-file')]
    assert [path.name for path in directory.iterdir()] == ['broken.json']
    # The move kept the original identity: the same run retained again is not a second obligation.
    spool.retainUsage(context('from-file'), 300, 'run-file')
    assert len(fake.hkeys(spool.SPOOL_KEY)) == 1


def test_a_file_that_conflicts_with_redis_stays_on_disk(fake, tmp_path):
    spool.retainUsage(context(), 100, 'run')
    directory = tmp_path / 'old-volume-spool'
    directory.mkdir()
    path = directory / (spool._key(context(), 'run') + '.json')
    path.write_text(json.dumps(spool._usage(context(), 999, 'run')), encoding='utf-8')
    assert spool.recoverSpooledUsage(Repository()) == {'settled': 1, 'errors': 1}
    assert path.exists()


def test_redis_down_fails_loudly_and_keeps_nothing_half_written(monkeypatch, caplog):
    class Down:
        def hsetnx(self, *args):
            raise redis.ConnectionError('Redis unavailable')
    monkeypatch.setattr(spool, '_client', lambda: Down())
    with caplog.at_level(logging.ERROR), pytest.raises(redis.ConnectionError):
        spool.retainUsage(context(), 100, 'run')
    assert 'not be spooled' in caplog.text and 'operation' in caplog.text


def test_spooled_entries_list_their_time_and_tokens(fake):
    spool.retainUsage(context(), 100, 'run')
    [(key, entry)] = spool.spooledUsage()
    assert key == spool._key(context(), 'run')
    assert entry['usage']['tokensUsed'] == 100 and entry['spooledAt'].endswith('+00:00')
