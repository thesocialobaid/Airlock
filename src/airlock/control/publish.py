"""Turns approved work into one pull request, however often it is retried.

Git and GitHub know nothing about leases, so a paused worker can always act late.
Safety comes from the order of three steps: read the branch, check the lease, then
push only if the branch has not moved. A worker that was replaced either fails the
check or finds that its replacement has already moved the branch.
"""

import subprocess
from typing import Protocol

from airlock.control.repo import ControlRepo
from airlock.control.tickets import Claim, State, TicketStore

PUSH_TRIES = 3


class PullRequests(Protocol):
    def find(self, branch: str) -> str | None:
        """Return the URL of the branch's pull request, open or closed."""

    def create(self, branch: str, title: str, body: str) -> str: ...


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
    """The only place that pushes, so nothing unsafe gets out, not even as a draft."""
    store.require_safe(commit_sha)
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
