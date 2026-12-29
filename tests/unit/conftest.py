import subprocess

import pytest

from airlock.control.publish import ControlRepo
from airlock.control.tickets import TicketStore


class Clock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def store(tmp_path, clock) -> TicketStore:
    return TicketStore(tmp_path / "airlock.db", lease_seconds=60, max_attempts=3, clock=clock)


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
