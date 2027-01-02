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
    NEEDS_ESCALATION = "needs_escalation"
    ESCALATED = "escalated"


@dataclass(frozen=True)
class Work:
    """A patch and the commit it produces, stored outside the sandbox to survive a crash."""

    base_sha: str
    patch: bytes
    commit_sha: str


@dataclass(frozen=True)
class Claim:
    """One worker's temporary ownership of a ticket.

    `attempt` rises with every claim. It is both the retry count and the fencing
    token, so it must never be reset. `work` has passed checks; `failed_work` is the
    latest patch that did not, kept so a person can see it.
    """

    ticket_id: int
    attempt: int
    state: State
    title: str
    body: str
    work: Work | None
    failed_work: Work | None
    last_failure: str | None

    @property
    def run_id(self) -> str:
        return f"{self.ticket_id}-{self.attempt}"


class LeaseLost(Exception):
    """This worker no longer owns the ticket and must stop."""


SCHEMA = """
CREATE TABLE IF NOT EXISTS tickets (
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'ready',
    attempt INTEGER NOT NULL DEFAULT 0,
    lease_expires_at REAL NOT NULL DEFAULT 0,
    base_sha TEXT,
    patch BLOB,
    commit_sha TEXT,
    failed_base_sha TEXT,
    failed_patch BLOB,
    failed_commit_sha TEXT,
    last_failure TEXT,
    outcome_url TEXT
) STRICT
"""
SAFE_COMMITS = "CREATE TABLE IF NOT EXISTS safe_commits (commit_sha TEXT PRIMARY KEY) STRICT"
UNFINISHED = "state NOT IN ('delivered', 'escalated')"


class UnsafeCommit(Exception):
    """This commit has not passed the patch check, so it must not leave this machine."""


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
        self._db.execute(SAFE_COMMITS)

    def close(self) -> None:
        self._db.close()

    def add(self, ticket_id: int, title: str, body: str) -> None:
        """Queue a ticket. Adding one that already exists changes nothing.

        The first text is kept, so editing an issue after it was accepted cannot
        slip new instructions to the Coder.
        """
        self._db.execute(
            "INSERT INTO tickets (id, title, body) VALUES (?, ?, ?) ON CONFLICT (id) DO NOTHING",
            (ticket_id, title, body),
        )

    def has(self, ticket_id: int) -> bool:
        query = "SELECT 1 FROM tickets WHERE id = ?"
        return self._db.execute(query, (ticket_id,)).fetchone() is not None

    def state(self, ticket_id: int) -> State:
        row = self._db.execute("SELECT state FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
        return State(row[0])

    def claim(self) -> Claim | None:
        """Lease the next free ticket, or return None if there is nothing to do.

        The attempt is counted before any work starts, so a ticket that crashes
        its worker every time still runs out of attempts. It is then offered as
        NEEDS_ESCALATION until a worker reports it with `escalated`.
        """
        with self._transaction() as now:
            self._db.execute(
                f"UPDATE tickets SET state = 'needs_escalation' "  # noqa: S608
                f"WHERE {UNFINISHED} AND lease_expires_at <= ? AND attempt >= ?",
                (now, self._max_attempts),
            )
            row = self._db.execute(
                f"UPDATE tickets SET attempt = attempt + 1, lease_expires_at = ? "  # noqa: S608
                f"WHERE id = (SELECT id FROM tickets WHERE {UNFINISHED} "
                f"AND lease_expires_at <= ? ORDER BY id LIMIT 1) "
                f"RETURNING id, attempt, state, title, body, last_failure, base_sha, patch, "
                f"commit_sha, failed_base_sha, failed_patch, failed_commit_sha",
                (now + self._lease_seconds, now),
            ).fetchone()
        if row is None:
            return None
        ticket_id, attempt, state, title, body, last_failure = row[:6]
        work = Work(*row[6:9]) if row[6] else None
        failed_work = Work(*row[9:]) if row[9] else None
        return Claim(
            ticket_id, attempt, State(state), title, body, work, failed_work, last_failure
        )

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

    def mark_safe(self, claim: Claim, commit_sha: str) -> None:
        """Record that one exact commit passed the patch check, and may be pushed.

        A commit's SHA covers its contents and its parent, so any change needs a new check.
        """
        with self._owned(claim):
            self._db.execute("INSERT OR IGNORE INTO safe_commits VALUES (?)", (commit_sha,))

    def require_safe(self, commit_sha: str) -> None:
        query = "SELECT 1 FROM safe_commits WHERE commit_sha = ?"
        if self._db.execute(query, (commit_sha,)).fetchone() is None:
            raise UnsafeCommit(f"{commit_sha} has not passed the patch check")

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
                "UPDATE tickets SET state = 'delivered', lease_expires_at = 0, outcome_url = ? "
                "WHERE id = ?",
                (pr_url, claim.ticket_id),
            )

    def fail(self, claim: Claim, reason: str, work: Work | None = None) -> None:
        """Give the ticket back so the next attempt starts clean.

        Pass `work` for a patch that failed its checks. A patch rejected after passing
        them is already stored. Without either, the previous failed patch is kept.
        """
        new = (work.base_sha, work.patch, work.commit_sha) if work else (None, None, None)
        with self._owned(claim, State.READY, State.CHECKS_PASSED, State.REVIEW_PASSED):
            self._db.execute(
                "UPDATE tickets SET state = 'ready', lease_expires_at = 0, last_failure = ?, "
                "failed_base_sha = COALESCE(?, base_sha, failed_base_sha), "
                "failed_patch = COALESCE(?, patch, failed_patch), "
                "failed_commit_sha = COALESCE(?, commit_sha, failed_commit_sha), "
                "base_sha = NULL, patch = NULL, commit_sha = NULL WHERE id = ?",
                (reason, *new, claim.ticket_id),
            )

    def escalated(self, claim: Claim, url: str) -> None:
        """Record where a person was told about the ticket: a draft PR or a comment."""
        with self._owned(claim, State.NEEDS_ESCALATION):
            self._db.execute(
                "UPDATE tickets SET state = 'escalated', lease_expires_at = 0, outcome_url = ? "
                "WHERE id = ?",
                (url, claim.ticket_id),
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
    def _owned(self, claim: Claim, *expected: State) -> Iterator[float]:
        """A transaction that only proceeds if `claim` is still current."""
        with self._transaction() as now:
            row = self._db.execute(
                "SELECT state FROM tickets WHERE id = ? AND attempt = ? AND lease_expires_at > ?",
                (claim.ticket_id, claim.attempt, now),
            ).fetchone()
            if row is None:
                raise LeaseLost(f"run {claim.run_id} no longer owns its ticket")
            if expected and row[0] not in expected:
                wanted = " or ".join(expected)
                raise ValueError(f"ticket {claim.ticket_id} is {row[0]}, expected {wanted}")
            yield now
