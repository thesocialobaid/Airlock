"""The ticket queue: who may work on a ticket, and which steps it has completed.

A lease saves duplicate work but cannot stop a paused worker from waking up late.
Every write here is therefore conditional on the attempt number, and side effects
outside this database need their own condition (see `publish`).
"""

import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path


class State(StrEnum):
    """The last step a ticket completed. Recovery continues from here."""

    READY = "ready"
    CHECKS_PASSED = "checks_passed"
    REVIEW_PASSED = "review_passed"
    DELIVERED = "delivered"
    ESCALATED = "escalated"


@dataclass(frozen=True)
class Work:
    """A patch that passed checks, stored outside the sandbox so it survives a crash."""

    base_sha: str
    patch: bytes
    commit_sha: str


@dataclass(frozen=True)
class Claim:
    """One worker's temporary ownership of a ticket.

    `attempt` rises with every claim. It is both the retry count and the fencing
    token, so it must never be reset.
    """

    ticket_id: int
    attempt: int
    state: State
    work: Work | None

    @property
    def run_id(self) -> str:
        return f"{self.ticket_id}-{self.attempt}"


class LeaseLost(Exception):
    """This worker no longer owns the ticket and must stop."""


SCHEMA = """
CREATE TABLE IF NOT EXISTS tickets (
    id INTEGER PRIMARY KEY,
    state TEXT NOT NULL DEFAULT 'ready',
    attempt INTEGER NOT NULL DEFAULT 0,
    lease_expires_at REAL NOT NULL DEFAULT 0,
    base_sha TEXT,
    patch BLOB,
    commit_sha TEXT,
    last_failure TEXT,
    pr_url TEXT
) STRICT
"""
UNFINISHED = "state NOT IN ('delivered', 'escalated')"


class TicketStore:
    """Use one store per thread. Any number of processes may share the file."""

    def __init__(
        self,
        path: Path,
        *,
        lease_seconds: float = 300,
        max_attempts: int = 3,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._lease_seconds = lease_seconds
        self._max_attempts = max_attempts
        self._clock = clock
        self._db = sqlite3.connect(path, timeout=30, isolation_level=None)
        self._db.execute("PRAGMA synchronous=FULL")  # a committed step survives a power cut
        self._db.execute(SCHEMA)

    def close(self) -> None:
        self._db.close()

    def add(self, ticket_id: int) -> None:
        """Queue a ticket. Adding one that already exists changes nothing."""
        self._db.execute("INSERT OR IGNORE INTO tickets (id) VALUES (?)", (ticket_id,))

    def state(self, ticket_id: int) -> State:
        row = self._db.execute("SELECT state FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
        return State(row[0])

    def claim(self) -> Claim | None:
        """Lease the next free ticket, or return None if there is nothing to do.

        The attempt is counted before any work starts, so a ticket that crashes
        its worker every time still runs out of attempts and is escalated.
        """
        with self._transaction() as now:
            self._db.execute(
                f"UPDATE tickets SET state = 'escalated' "  # noqa: S608
                f"WHERE {UNFINISHED} AND lease_expires_at <= ? AND attempt >= ?",
                (now, self._max_attempts),
            )
            row = self._db.execute(
                f"UPDATE tickets SET attempt = attempt + 1, lease_expires_at = ? "  # noqa: S608
                f"WHERE id = (SELECT id FROM tickets WHERE {UNFINISHED} "
                f"AND lease_expires_at <= ? ORDER BY id LIMIT 1) "
                f"RETURNING id, attempt, state, base_sha, patch, commit_sha",
                (now + self._lease_seconds, now),
            ).fetchone()
        if row is None:
            return None
        ticket_id, attempt, state, *work = row
        return Claim(ticket_id, attempt, State(state), Work(*work) if work[0] else None)

    def check(self, claim: Claim) -> None:
        """Raise LeaseLost unless this worker still owns the ticket."""
        with self._owned(claim):
            pass

    def renew(self, claim: Claim) -> None:
        """Extend the lease. Call this well within `lease_seconds` while working."""
        with self._owned(claim) as now:
            self._db.execute(
                "UPDATE tickets SET lease_expires_at = ? WHERE id = ?",
                (now + self._lease_seconds, claim.ticket_id),
            )

    def checks_passed(self, claim: Claim, work: Work) -> Claim:
        with self._owned(claim, State.READY):
            self._db.execute(
                "UPDATE tickets SET state = 'checks_passed', base_sha = ?, patch = ?, "
                "commit_sha = ? WHERE id = ?",
                (work.base_sha, work.patch, work.commit_sha, claim.ticket_id),
            )
        return replace(claim, state=State.CHECKS_PASSED, work=work)

    def review_passed(self, claim: Claim, commit_sha: str) -> Claim:
        """Record approval of one exact commit."""
        with self._owned(claim, State.CHECKS_PASSED):
            changed = self._db.execute(
                "UPDATE tickets SET state = 'review_passed' WHERE id = ? AND commit_sha = ?",
                (claim.ticket_id, commit_sha),
            ).rowcount
            if not changed:
                raise ValueError(f"{commit_sha} is not the commit that passed checks")
        return replace(claim, state=State.REVIEW_PASSED)

    def delivered(self, claim: Claim, pr_url: str) -> None:
        with self._owned(claim, State.REVIEW_PASSED):
            self._db.execute(
                "UPDATE tickets SET state = 'delivered', lease_expires_at = 0, pr_url = ? "
                "WHERE id = ?",
                (pr_url, claim.ticket_id),
            )

    def fail(self, claim: Claim, reason: str) -> None:
        """Discard this attempt's patch and give the ticket back."""
        with self._owned(claim):
            self._db.execute(
                "UPDATE tickets SET state = 'ready', lease_expires_at = 0, base_sha = NULL, "
                "patch = NULL, commit_sha = NULL, last_failure = ? WHERE id = ?",
                (reason, claim.ticket_id),
            )

    def live_run_ids(self) -> set[str]:
        """Runs whose lease has not expired."""
        rows = self._db.execute(
            "SELECT id, attempt FROM tickets WHERE lease_expires_at > ?", (self._clock(),)
        )
        return {f"{ticket_id}-{attempt}" for ticket_id, attempt in rows}

    @contextmanager
    def _transaction(self) -> Iterator[float]:
        """Hold the write lock, yielding a time read after the lock was acquired."""
        self._db.execute("BEGIN IMMEDIATE")
        try:
            yield self._clock()
        except BaseException:
            self._db.execute("ROLLBACK")
            raise
        self._db.execute("COMMIT")

    @contextmanager
    def _owned(self, claim: Claim, expected: State | None = None) -> Iterator[float]:
        """A transaction that only proceeds if `claim` is still current."""
        with self._transaction() as now:
            row = self._db.execute(
                "SELECT state FROM tickets WHERE id = ? AND attempt = ? AND lease_expires_at > ?",
                (claim.ticket_id, claim.attempt, now),
            ).fetchone()
            if row is None:
                raise LeaseLost(f"run {claim.run_id} no longer owns its ticket")
            if expected and row[0] != expected:
                raise ValueError(f"ticket {claim.ticket_id} is {row[0]}, expected {expected}")
            yield now
