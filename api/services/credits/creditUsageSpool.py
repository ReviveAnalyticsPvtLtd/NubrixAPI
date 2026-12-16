"""Keep measured usage while SQL is down, so recovery can settle it later.

Entries live in one Redis hash, write-once per measurement. Redis runs with an append-only log
(fsync every second), so an entry survives a Redis restart.
"""
from dataclasses import asdict
from datetime import datetime, timezone
from hashlib import sha256
import json
import logging
import os
from pathlib import Path
from api.services.billing.billingClient import getBillingRedisClient

logger = logging.getLogger(__name__)
SPOOL_KEY = 'credits:usage-spool'


def _client():
    return getBillingRedisClient()


def _key(context, runId):
    return sha256(json.dumps([context.userId, context.operationId, str(runId)]).encode()).hexdigest()


def _usage(context, tokensUsed, runId):
    return {**asdict(context), 'admittedAt': context.admittedAt.isoformat(),
        'runId': str(runId), 'tokensUsed': int(tokensUsed)}


def _put(client, key, usage, spooledAt):
    entry = json.dumps({'usage': usage, 'spooledAt': spooledAt}, sort_keys=True)
    while not client.hsetnx(SPOOL_KEY, key, entry):
        existing = client.hget(SPOOL_KEY, key)
        if existing is not None:
            # Never replace another worker's measured obligation.
            if json.loads(existing)['usage'] != usage:
                raise ValueError('CREDIT_USAGE_IDENTITY_CONFLICT')
            return
        # Settled and deleted between the two calls: keep this measurement again, as before.


def retainUsage(context, tokensUsed, runId):
    usage = _usage(context, tokensUsed, runId)
    try:
        _put(_client(), _key(context, runId), usage, datetime.now(timezone.utc).isoformat())
    except ValueError:
        raise
    except Exception:
        # Not recorded anywhere: this run goes unbilled unless someone settles it by hand.
        logger.error('Credit usage could not be spooled: user=%s operation=%s run=%s tokens=%s',
            context.userId, context.operationId, runId, usage['tokensUsed'], exc_info=True)
        raise


def spooledUsage():
    """Every waiting entry as (key, {'usage', 'spooledAt'}), oldest key first."""
    return sorted((key, json.loads(entry)) for key, entry in _client().hgetall(SPOOL_KEY).items())


def _drainOldSpoolFiles(client):
    # One-time move from the file spool on the old Railway volume; remove once no deployment sets CREDIT_USAGE_SPOOL_DIR.
    errors = 0
    for path in sorted(Path(os.environ.get('CREDIT_USAGE_SPOOL_DIR', '.runtime/credit-usage')).glob('*.json')):
        try:
            spooledAt = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat()
            _put(client, path.stem, json.loads(path.read_text(encoding='utf-8')), spooledAt)
            path.unlink()
        except Exception:
            logger.error('Old credit usage spool file could not be moved to Redis: %s', path.name, exc_info=True)
            errors += 1
    return errors


def recoverSpooledUsage(repository, limit=100):
    client = _client()
    summary = {'settled': 0, 'errors': _drainOldSpoolFiles(client)}
    try:
        keys = sorted(client.hkeys(SPOOL_KEY))[:limit]
    except Exception:
        # The rest of reconciliation still runs; the entries wait in Redis for the next pass.
        logger.error('Credit usage spool could not be read', exc_info=True)
        summary['errors'] += 1
        return summary
    for key in keys:
        try:
            entry = client.hget(SPOOL_KEY, key)
            if entry is None:
                continue
            data = json.loads(entry)['usage']
            context = repository._context(data)
            repository.reportUsage(context, data['tokensUsed'], data['runId'])
            repository.settle(context, data['tokensUsed'], data['runId'])
            client.hdel(SPOOL_KEY, key)
            summary['settled'] += 1
        except Exception:
            summary['errors'] += 1
    return summary
