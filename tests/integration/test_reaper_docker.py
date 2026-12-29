"""The reaper against a real Docker engine."""

import subprocess
import uuid

import pytest

from airlock.control.reaper import DockerSandboxes, reap
from airlock.control.tickets import TicketStore

pytestmark = pytest.mark.integration


def docker(*args):
    done = subprocess.run(["docker", *args], check=True, capture_output=True, text=True)  # noqa: S603, S607
    return done.stdout.strip()


def test_running_container_of_a_dead_run_is_removed(tmp_path):
    instance, other = f"test-{uuid.uuid4().hex}", f"test-{uuid.uuid4().hex}"
    store = TicketStore(tmp_path / "airlock.db")
    store.add(1, "Title", "Body")
    live = store.claim().run_id
    sandboxes = DockerSandboxes(instance)

    def start(owner, run_id):
        labels = DockerSandboxes(owner).labels(run_id)
        flags = [f"--label={key}={value}" for key, value in labels.items()]
        docker("run", "-d", "--network=none", *flags, "busybox", "sleep", "300")

    try:
        for owner, run_id in ((instance, live), (instance, "9-1"), (other, "9-1")):
            start(owner, run_id)
        assert sandboxes.run_ids() == {live, "9-1"}
        reap(store, [sandboxes])
        assert sandboxes.run_ids() == {live}
        assert DockerSandboxes(other).run_ids() == {"9-1"}
        sandboxes.remove("9-1")  # already gone: removing again is not an error
    finally:
        # By label, because a container that failed to start still exists.
        for owner in (instance, other):
            leftover = docker("ps", "-aq", f"--filter=label=airlock.instance={owner}").split()
            if leftover:
                docker("rm", "-f", *leftover)
