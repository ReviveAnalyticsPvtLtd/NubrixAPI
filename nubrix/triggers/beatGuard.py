"""Let only one Celery beat send each scheduled run, so overlapping deployments do not run jobs twice.

During a deploy the old and the new container each run a beat. Before sending, a beat claims the run's
slot (job name + the minute it is sent in) in Redis; the beat that loses the claim skips that run.
Unlike a leader lock, nothing waits for a lock to expire, so no run is lost at the hand-over.
"""
from datetime import datetime, timezone
import logging
from celery.beat import PersistentScheduler
from api.services.billing.billingClient import getBillingRedisClient

logger = logging.getLogger(__name__)
CLAIM_PREFIX = 'celery-beat:sent:'
CLAIM_SECONDS = 3600  # far longer than two beats can disagree about one run


def _client():
    return getBillingRedisClient()


def _now():
    return datetime.now(timezone.utc)


def _slot():
    # Every schedule is a whole-minute crontab, and a beat sends a due run within seconds of its minute,
    # so the minute it sends in names the run in both beats.
    # shortcut: a run sent over a minute late takes the next minute's name; key on the crontab time if beats ever lag that much.
    return _now().replace(second=0, microsecond=0).isoformat()


class SingleSendScheduler(PersistentScheduler):
    def apply_entry(self, entry, producer=None):
        claim = CLAIM_PREFIX + entry.name + ':' + _slot()
        try:
            claimed = _client().set(claim, '1', nx=True, ex=CLAIM_SECONDS)
        except Exception:
            # Same Redis as the broker: if it is down, the send would fail too.
            logger.error('Scheduler: could not claim %s, not sent', claim, exc_info=True)
            return
        if not claimed:
            logger.info('Scheduler: %s already sent by another beat', claim)
            return
        super().apply_entry(entry, producer=producer)
