"""Publishing against real Git repositories. Only GitHub's PR API is faked."""

import subprocess

import pytest

from airlock.control.publish import ControlRepo, publish
from airlock.control.tickets import LeaseLost, State, Work


def git(cwd, *args):
    done = subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)  # noqa: S603, S607
    return done.stdout.strip()


def patch(text):
    return (
        "diff --git a/new.txt b/new.txt\nnew file mode 100644\n--- /dev/null\n+++ b/new.txt\n"
        f"@@ -0,0 +1 @@\n+{text}\n"
    ).encode()


class FakePullRequests:
    def __init__(self):
        self.created = []
        self.lose_next_reply = False

    def find(self, branch):
        return next((url for b, url in self.created if b == branch), None)

    def create(self, branch, title, body):
        url = f"https://example.test/pr/{len(self.created) + 1}"
        self.created.append((branch, url))
        if self.lose_next_reply:
            self.lose_next_reply = False
            raise TimeoutError("no response from GitHub")
        return url


@pytest.fixture
def prs():
    return FakePullRequests()


@pytest.fixture
def remote(tmp_path):
    path = tmp_path / "remote.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(path))
    return path


@pytest.fixture
def repo(tmp_path, remote):
    seed = tmp_path / "seed"
    git(tmp_path, "init", "-q", "-b", "main", str(seed))
    (seed / "README").write_text("hi\n")
    git(seed, "add", ".")
    git(seed, "-c", "user.name=t", "-c", "user.email=t@example.test", "commit", "-qm", "init")
    git(seed, "push", "-q", str(remote), "main")
    git(tmp_path, "clone", "-q", "--bare", str(remote), "control.git")
    return ControlRepo(tmp_path / "control.git", str(remote))


def approve(store, repo, claim, text):
    base = repo.remote_head("main")
    commit = repo.commit_patch(base, patch(text), claim.ticket_id)
    claim = store.checks_passed(claim, Work(base, patch(text), commit))
    return store.review_passed(claim, commit)


def send(store, repo, prs, claim):
    return publish(store, repo, prs, claim, title="Fix", body="Closes #1")


def test_publishes_the_approved_commit(store, repo, prs, remote):
    store.add(1)
    claim = approve(store, repo, store.claim(), "hello")
    url = send(store, repo, prs, claim)
    assert repo.remote_head("airlock/ticket-1") == claim.work.commit_sha
    assert git(remote, "show", "airlock/ticket-1:new.txt") == "hello"
    assert prs.created == [("airlock/ticket-1", url)]
    assert store.state(1) is State.DELIVERED


def test_the_same_patch_always_builds_the_same_commit(repo):
    base = repo.remote_head("main")
    assert repo.commit_patch(base, patch("x"), 1) == repo.commit_patch(base, patch("x"), 1)


def test_a_lost_github_reply_does_not_open_a_second_pr(store, repo, prs):
    store.add(1)
    claim = approve(store, repo, store.claim(), "hello")
    prs.lose_next_reply = True
    with pytest.raises(TimeoutError):
        send(store, repo, prs, claim)
    url = send(store, repo, prs, claim)
    assert prs.created == [("airlock/ticket-1", url)]


def test_a_crash_before_recording_the_pr_is_recovered(store, repo, prs, clock):
    store.add(1)
    claim = approve(store, repo, store.claim(), "hello")
    prs.lose_next_reply = True
    with pytest.raises(TimeoutError):
        send(store, repo, prs, claim)
    clock.now += 60
    send(store, repo, prs, store.claim())
    assert len(prs.created) == 1
    assert store.state(1) is State.DELIVERED


class PausedRepo(ControlRepo):
    """Falls asleep once, just before one chosen Git operation."""

    def sleep_before(self, operation, while_asleep):
        original = getattr(self, operation)

        def paused(*args, **kwargs):
            object.__setattr__(self, operation, original)
            while_asleep()
            return original(*args, **kwargs)

        object.__setattr__(self, operation, paused)


def replacement(store, repo, clock):
    """Worker B takes over ticket 1 with different work."""
    clock.now += 60
    claim = store.claim()
    store.fail(claim, "start again")
    return approve(store, repo, store.claim(), "from B")


@pytest.mark.parametrize("operation", ["remote_head", "push"])
def test_a_paused_worker_cannot_overwrite_its_replacement(store, repo, prs, clock, operation):
    store.add(1)
    a = approve(store, repo, store.claim(), "from A")
    sleepy = PausedRepo(repo.path, repo.remote)
    b = None

    def b_publishes():
        nonlocal b
        b = replacement(store, repo, clock)
        send(store, repo, prs, b)

    sleepy.sleep_before(operation, b_publishes)
    with pytest.raises(LeaseLost):
        send(store, sleepy, prs, a)
    assert repo.remote_head("airlock/ticket-1") == b.work.commit_sha
    assert len(prs.created) == 1


def test_the_owner_replaces_a_late_push_from_a_paused_worker(store, repo, prs, clock):
    store.add(1)
    a = approve(store, repo, store.claim(), "from A")
    b = replacement(store, repo, clock)
    sleepy = PausedRepo(repo.path, repo.remote)
    late_push = lambda: repo.push("airlock/ticket-1", a.work.commit_sha, None)  # noqa: E731
    sleepy.sleep_before("push", late_push)
    send(store, sleepy, prs, b)
    assert repo.remote_head("airlock/ticket-1") == b.work.commit_sha


def test_unreviewed_work_is_not_published(store, repo, prs):
    store.add(1)
    with pytest.raises(ValueError, match="review"):
        send(store, repo, prs, store.claim())
    assert prs.created == []


def test_a_persistent_push_failure_is_raised(store, repo, prs, remote):
    store.add(1)
    claim = approve(store, repo, store.claim(), "hello")
    hook = remote / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\nexit 1\n", newline="\n")
    hook.chmod(0o755)
    with pytest.raises(subprocess.CalledProcessError):
        send(store, repo, prs, claim)
    assert prs.created == []
