"""Concurrency tests. They need Postgres, because SQLite serializes all writes and cannot
show these races. Run with TEST_DATABASE_URL=postgresql://user:pass@host/db."""
import os
from concurrent.futures import ThreadPoolExecutor

import pytest

from upi import core

PG = os.environ.get("TEST_DATABASE_URL", "").startswith("postgresql")
pytestmark = pytest.mark.skipif(not PG, reason="needs TEST_DATABASE_URL pointing at Postgres")


@pytest.fixture
def users():
    with core.SessionLocal() as db:
        core.register(db, "Alice", "9100000001", "1234", "alice", "demobank")
        core.register(db, "Bob", "9100000002", "1234", "bob", "alphabank")
    return "alice@demobank", "bob@alphabank"


def topup(vpa, rupees):
    with core.SessionLocal() as db:
        core.topup(db, vpa, rupees * 100)


def balance(vpa):
    with core.SessionLocal() as db:
        return core.balance(db, vpa)


def audit():
    with core.SessionLocal() as db:
        return core.check_ledger(db)


def attempt(payer, payee, rupees, key=None):
    with core.SessionLocal() as db:
        try:
            t, _ = core.pay(db, payer, "1234", payee, rupees * 100, "", key)
            return t.status, t.id
        except core.PaymentError as e:
            return f"ERR {e}", None


def run(jobs, workers=10):
    # .result() re-raises anything that is not a PaymentError, such as a database deadlock.
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return [f.result() for f in [pool.submit(attempt, *j) for j in jobs]]


def test_no_double_spend_under_concurrency(users):
    a, b = users
    topup(a, 100)
    statuses = sorted(s for s, _ in run([(a, b, 100)] * 5, workers=5))
    assert statuses == ["FAILED"] * 4 + ["SUCCESS"]
    assert balance(a) == 0 and balance(b) == 10000
    assert audit() == []


def test_opposite_transfers_do_not_deadlock(users):
    a, b = users
    topup(a, 100)
    topup(b, 100)
    results = run([(a, b, 1)] * 5 + [(b, a, 1)] * 5)
    assert [s for s, _ in results] == ["SUCCESS"] * 10
    assert balance(a) == 10000 and balance(b) == 10000
    assert audit() == []


def test_same_idempotency_key_under_concurrency_moves_money_once(users):
    a, b = users
    topup(a, 100)
    results = run([(a, b, 10, "order-7")] * 5)
    assert all(s == "SUCCESS" for s, _ in results)
    assert len({i for _, i in results}) == 1
    assert balance(a) == 9000 and balance(b) == 1000
    assert audit() == []


def test_collect_can_only_be_paid_once(users):
    a, b = users  # b asks a for money
    topup(a, 100)
    with core.SessionLocal() as db:
        t = core.request_collect(db, b, a, 2000, "lunch")

    def respond():
        with core.SessionLocal() as db:
            try:
                return core.respond_collect(db, a, "1234", t.id, True).status
            except core.PaymentError as e:
                return f"ERR {e}"

    with ThreadPoolExecutor(max_workers=5) as pool:
        outcomes = [f.result() for f in [pool.submit(respond) for _ in range(5)]]
    assert outcomes.count("SUCCESS") == 1
    assert all(o == "SUCCESS" or o.startswith("ERR request is already") for o in outcomes)
    assert balance(a) == 8000 and balance(b) == 2000
    assert audit() == []
