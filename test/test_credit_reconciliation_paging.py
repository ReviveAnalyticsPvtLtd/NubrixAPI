"""The hourly credit reconciliation reaches every user, not only the first database read."""
from collections import Counter

from nubrix.triggers.tasks import creditReconciliationTask
from nubrix.triggers.tasks.creditReconciliationTask import CreditReconciliationTask


ROW_LIMIT = 1000


class CappedBalances:
    """Returns at most ROW_LIMIT rows per read, as Postgrest does, and in table order unless asked."""

    def __init__(self, quotas, afterRead=None):
        self.quotas, self.afterRead = quotas, afterRead

    def table(self, name):
        assert name == "credit_balances"
        return CappedQuery(self)


class CappedQuery:
    def __init__(self, database):
        self.database, self.filters, self.key, self.window = database, [], None, slice(None)

    def select(self, _columns):
        return self

    def gt(self, column, value):
        self.filters.append((column, value))
        return self

    def order(self, column):
        self.key = column
        return self

    def limit(self, count):
        self.window = slice(count)
        return self

    def range(self, start, end):
        self.window = slice(start, end + 1)
        return self

    def execute(self):
        rows = [{"user_id": user, "monthly_token_quota": quota} for user, quota in self.database.quotas.items()]
        rows = [row for row in rows if all(row[column] > value for column, value in self.filters)]
        if self.key:
            rows.sort(key=lambda row: row[self.key])
        page = rows[self.window][:ROW_LIMIT]
        if self.database.afterRead:
            self.database.afterRead(page)
        return type("Result", (), {"data": page})()


class Credits:
    def __init__(self, failing=None):
        self.calls, self.failing = Counter(), failing

    def reconcile(self, userId):
        self.calls[userId] += 1
        if userId == self.failing:
            raise RuntimeError("database unavailable")


def balances(count):
    """Quotas stored in an order that is not the user order."""
    return {f"user-{number:05d}": 100 for number in reversed(range(count))}


def run(monkeypatch, database, credits):
    monkeypatch.setattr(creditReconciliationTask, "sweepStuckTopupPurchases", lambda: {"checked": 0, "granted": 0})
    return CreditReconciliationTask(database, credits).execute()


def test_every_user_past_the_row_limit_is_reconciled_once_and_one_failure_does_not_stop_the_rest(monkeypatch):
    quotas = {**balances(2 * ROW_LIMIT + 1), "no-quota": 0}
    credits = Credits(failing="user-00500")
    result = run(monkeypatch, CappedBalances(quotas), credits)
    assert credits.calls == Counter(set(quotas) - {"no-quota"})
    assert result["reconciledCount"] == 2 * ROW_LIMIT


def test_no_user_is_skipped_when_others_lose_their_quota_between_reads(monkeypatch):
    quotas = balances(2 * ROW_LIMIT)

    def expireFirstTen(page):
        quotas.update({row["user_id"]: 0 for row in page[:10]})

    credits = Credits()
    run(monkeypatch, CappedBalances(quotas, expireFirstTen), credits)
    assert credits.calls == Counter(list(quotas))
