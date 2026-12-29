"""Turns approved work into one pull request, however often it is retried.

Git and GitHub know nothing about leases, so a paused worker can always act late.
Safety comes from the order of three steps: read the branch, check the lease, then
push only if the branch has not moved. A worker that was replaced either fails the
check or finds that its replacement has already moved the branch.
"""

import os
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from airlock.control._process import run
from airlock.control.tickets import Claim, State, TicketStore

PUSH_TRIES = 3


class PullRequests(Protocol):
    def find(self, branch: str) -> str | None:
        """Return the URL of the branch's pull request, open or closed."""

    def create(self, branch: str, title: str, body: str) -> str: ...


@dataclass(frozen=True)
class ControlRepo:
    """The control plane's own bare clone. Repository code is never checked out here."""

    path: Path
    remote: str

    def commit_patch(self, base_sha: str, patch: bytes, ticket_id: int) -> str:
        """Commit a patch without a working tree. The same input gives the same SHA."""
        date = f"{self._git('show', '-s', '--format=%ct', base_sha)} +0000"
        with tempfile.TemporaryDirectory() as folder:
            env = {"GIT_INDEX_FILE": str(Path(folder) / "index")}
            for role in ("AUTHOR", "COMMITTER"):
                env[f"GIT_{role}_NAME"] = "Airlock"
                env[f"GIT_{role}_EMAIL"] = "airlock@localhost"
                env[f"GIT_{role}_DATE"] = date
            self._git("read-tree", base_sha, env=env)
            self._git("apply", "--cached", "--whitespace=nowarn", "-", stdin=patch, env=env)
            tree = self._git("write-tree", env=env)
            message = f"Resolve ticket #{ticket_id}"
            return self._git("commit-tree", tree, "-p", base_sha, "-m", message, env=env)

    def remote_head(self, branch: str) -> str | None:
        line = self._git("ls-remote", self.remote, f"refs/heads/{branch}")
        return line.split()[0] if line else None

    def push(self, branch: str, commit_sha: str, expected: str | None) -> None:
        """Move the branch only if it is still at `expected` (None: does not exist)."""
        ref = f"refs/heads/{branch}"
        lease = f"--force-with-lease={ref}:{expected or ''}"
        self._git("push", lease, self.remote, f"{commit_sha}:{ref}")

    def _git(self, *args: str, stdin: bytes = b"", env: dict[str, str] | None = None) -> str:
        no_hooks = f"core.hooksPath={os.devnull}"
        return run("git", "-C", str(self.path), "-c", no_hooks, *args, stdin=stdin, env=env)


def publish(
    store: TicketStore,
    repo: ControlRepo,
    prs: PullRequests,
    claim: Claim,
    *,
    title: str,
    body: str,
) -> str:
    """Push the approved commit and open its pull request.

    If this raises anything but LeaseLost, the outcome is unknown: call it again.
    """
    if claim.state is not State.REVIEW_PASSED or claim.work is None:
        raise ValueError(f"run {claim.run_id} has not passed review")
    work = claim.work
    # Rebuilt rather than trusted: a crash may have lost the original commit object.
    commit_sha = repo.commit_patch(work.base_sha, work.patch, claim.ticket_id)
    if commit_sha != work.commit_sha:
        raise ValueError(f"rebuilt commit {commit_sha} is not the approved {work.commit_sha}")

    branch = f"airlock/ticket-{claim.ticket_id}"
    _move_branch(store, repo, claim, branch, commit_sha)
    store.check(claim)
    url = prs.find(branch) or prs.create(branch, title, body)
    store.delivered(claim, url)
    return url


def _move_branch(
    store: TicketStore, repo: ControlRepo, claim: Claim, branch: str, commit_sha: str
) -> None:
    for tries_left in reversed(range(PUSH_TRIES)):
        head = repo.remote_head(branch)  # must be read before the lease is checked
        store.check(claim)
        if head == commit_sha:
            return
        try:
            repo.push(branch, commit_sha, expected=head)
            return
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            # Someone else moved the branch, or the reply was lost. Look again.
            if not tries_left:
                raise
