"""Claiming, fencing and crash recovery, against a real SQLite file."""

import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from airlock.control.tickets import LeaseLost, State, TicketStore, Work

WORK = Work(base_sha="b" * 40, patch=b"diff", commit_sha="c" * 40)

CRASHING_WORKER = """
import sys, time
from airlock.control.tickets import TicketStore
store = TicketStore(sys.argv[1], lease_seconds=60)
store.add(1); store.add(2)
store.claim()
store._db.execute("BEGIN IMMEDIATE")
store._db.execute("DELETE FROM tickets")
print("ready", flush=True)
time.sleep(60)
"""


def test_a_claimed_ticket_is_not_offered_again(store):
    store.add(1)
    assert store.claim().ticket_id == 1
    assert store.claim() is None


def test_adding_a_ticket_twice_does_not_reset_it(store):
    store.add(1)
    store.claim()
    store.add(1)
    assert store.claim() is None


def test_parallel_workers_never_claim_the_same_ticket(tmp_path):
    path = tmp_path / "shared.db"
    setup = TicketStore(path)
    for ticket_id in range(1, 41):
        setup.add(ticket_id)

    def drain(_):
        store = TicketStore(path)
        claimed = []
        while claim := store.claim():
            claimed.append(claim.ticket_id)
        store.close()
        return claimed

    with ThreadPoolExecutor(4) as pool:
        claimed = [ticket for batch in pool.map(drain, range(4)) for ticket in batch]
    assert sorted(claimed) == list(range(1, 41))


def test_an_expired_lease_returns_the_ticket_with_a_higher_attempt(store, clock):
    store.add(1)
    first = store.claim()
    clock.now += 60
    second = store.claim()
    assert (second.ticket_id, second.attempt) == (1, first.attempt + 1)
    assert second.run_id != first.run_id


def test_renewing_keeps_the_ticket(store, clock):
    store.add(1)
    claim = store.claim()
    clock.now += 50
    store.renew(claim)
    clock.now += 50
    assert store.claim() is None


def test_a_replaced_worker_cannot_write(store, clock):
    store.add(1)
    stale = store.claim()
    clock.now += 60
    store.claim()
    for write in (
        lambda: store.check(stale),
        lambda: store.renew(stale),
        lambda: store.checks_passed(stale, WORK),
        lambda: store.fail(stale, "late"),
    ):
        with pytest.raises(LeaseLost):
            write()


def test_an_expired_worker_cannot_write_even_before_it_is_replaced(store, clock):
    store.add(1)
    claim = store.claim()
    clock.now += 60
    with pytest.raises(LeaseLost):
        store.renew(claim)


def test_recovery_resumes_from_the_last_completed_step(store, clock):
    store.add(1)
    store.checks_passed(store.claim(), WORK)
    clock.now += 60
    recovered = store.claim()
    assert (recovered.state, recovered.work) == (State.CHECKS_PASSED, WORK)


def test_a_rejected_patch_is_discarded(store):
    store.add(1)
    claim = store.checks_passed(store.claim(), WORK)
    store.fail(claim, "review rejected")
    retry = store.claim()
    assert (retry.state, retry.work, retry.attempt) == (State.READY, None, 2)


def test_review_must_approve_the_commit_that_passed_checks(store):
    store.add(1)
    claim = store.checks_passed(store.claim(), WORK)
    with pytest.raises(ValueError, match="commit"):
        store.review_passed(claim, "d" * 40)


def test_steps_cannot_be_skipped(store):
    store.add(1)
    with pytest.raises(ValueError, match="ready"):
        store.review_passed(store.claim(), WORK.commit_sha)


def test_a_ticket_that_keeps_crashing_workers_is_escalated(store, clock):
    store.add(1)
    for _ in range(3):
        assert store.claim() is not None
        clock.now += 60
    assert store.claim() is None
    assert store.state(1) is State.ESCALATED


def test_a_delivered_ticket_is_finished(store, clock):
    store.add(1)
    claim = store.checks_passed(store.claim(), WORK)
    claim = store.review_passed(claim, WORK.commit_sha)
    store.delivered(claim, "https://example.test/pr/1")
    clock.now += 60
    assert store.claim() is None
    assert store.state(1) is State.DELIVERED


def test_a_killed_process_leaves_the_ticket_recoverable(tmp_path):
    """A real kill: the child claims, then dies inside a second, uncommitted transaction."""
    path = tmp_path / "crash.db"
    child = subprocess.Popen(  # noqa: S603
        [sys.executable, "-c", CRASHING_WORKER, str(path)],
        stdout=subprocess.PIPE,
        text=True,
        env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
    )
    try:
        assert child.stdout.readline().strip() == "ready"
    finally:
        child.kill()
        child.communicate()

    after = TicketStore(path, clock=lambda: time.time() + 61)
    recovered = after.claim()
    assert (recovered.ticket_id, recovered.attempt) == (1, 2)
    assert after.claim().ticket_id == 2
