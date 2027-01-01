"""Hostile commands in real sandboxes.

Set AIRLOCK_TEST_RUNTIME=runsc to run them behind gVisor, as CI does.
"""

import io
import os
import platform
import subprocess
import sys
import tarfile
import time
import uuid
from dataclasses import replace

import pytest

from airlock.contracts.sandbox import Job, Limits
from airlock.control import sandbox
from airlock.control.reaper import DockerSandboxes
from airlock.control.sandbox import UnsafeSandbox, run_job

pytestmark = pytest.mark.integration

RUNTIME = os.environ.get("AIRLOCK_TEST_RUNTIME", "runc")
# gVisor itself uses part of the memory and process limits, so these cannot be tiny.
SMALL = Limits(memory_mb=256, disk_mb=16, cpus=1, processes=128, timeout_seconds=20)


@pytest.fixture(scope="module", autouse=True)
def image():
    found = subprocess.run(["docker", "image", "inspect", "busybox"], capture_output=True)  # noqa: S607
    if found.returncode:
        subprocess.run(["docker", "pull", "-q", "busybox"], check=True)  # noqa: S607


@pytest.fixture
def sandboxes():
    """Every test also proves that its sandbox was removed."""
    sandboxes = DockerSandboxes(f"test-{uuid.uuid4().hex}")
    try:
        yield sandboxes
        assert sandboxes.run_ids() == set()
    finally:
        sandboxes.remove("1-1")


def repo_files():
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        entry = tarfile.TarInfo("src/hello.txt")
        entry.size = 5
        tar.addfile(entry, io.BytesIO(b"hello"))
    return buffer.getvalue()


def run(sandboxes, script, limits=SMALL):
    job = Job("busybox", ("sh", "-c", script), repo_files(), limits)
    return run_job(sandboxes, "1-1", job, runtime=RUNTIME)


@pytest.mark.skipif(sys.platform != "linux", reason="Docker runs in a virtual machine here")
def test_only_gvisor_hides_the_host_kernel(sandboxes):
    sees_host_kernel = run(sandboxes, "uname -r").output.strip() == platform.release()
    assert sees_host_kernel is (RUNTIME == "runc")


@pytest.mark.skipif(RUNTIME != "runc", reason="gVisor is installed here")
def test_without_gvisor_nothing_runs_unless_asked_for_by_name(sandboxes):
    with pytest.raises(subprocess.CalledProcessError) as refused:
        run_job(sandboxes, "1-1", Job("busybox", ("true",), repo_files(), SMALL))
    assert b"runsc" in refused.value.stderr


def test_runs_the_command_on_the_files_and_measures_it(sandboxes):
    result = run(sandboxes, "cat src/hello.txt && echo changed > src/hello.txt && cat src/*")
    assert (result.exit_code, result.output, result.timed_out) == (0, "hellochanged\n", False)
    assert result.startup_ms > 0


def test_reports_the_real_exit_code_and_errors(sandboxes):
    result = run(sandboxes, "echo 'all tests pass'; echo boom >&2; exit 3")
    assert result.exit_code == 3
    assert "boom" in result.output


def test_a_hostile_command_gains_nothing(sandboxes):
    result = run(
        sandboxes,
        """
        id -u
        touch /etc/x 2>/dev/null && echo WROTE_SYSTEM
        tail -n +3 /proc/net/dev | cut -d: -f1 | tr -d ' '
        wget -q -T 3 -O- http://1.1.1.1 2>/dev/null && echo HAS_NETWORK
        ls /var/run/docker.sock 2>/dev/null && echo HAS_DOCKER
        grep CapEff /proc/self/status
        env | cut -d= -f1 | sort | tr '\\n' ' '
        """,
    )
    lines = result.output.split("\n")
    assert lines[0] == "1000"
    assert lines[1] == "lo"  # no way out: only the sandbox's link to itself
    assert lines[2].split() == ["CapEff:", "0000000000000000"]
    assert set(lines[3].split()) <= {"HOME", "HOSTNAME", "PATH", "PWD", "SHLVL"}


def test_a_command_that_never_ends_is_stopped(sandboxes):
    started = time.monotonic()
    limits = replace(SMALL, timeout_seconds=2)
    result = run(sandboxes, "echo started; sleep 300", limits)
    assert (result.exit_code, result.timed_out, result.output) == (None, True, "started\n")
    assert time.monotonic() - started < 20


# Hitting a limit kills only the command under runc, but may end the whole sandbox under
# gVisor. Either way the job must be reported as failed.


def test_using_too_much_memory_fails_the_command(sandboxes):
    result = run(sandboxes, "echo started; tail /dev/zero; exit $?")
    assert result.output.startswith("started")
    assert result.exit_code not in (0, None)


def test_filling_the_disk_fails_the_command(sandboxes):
    result = run(sandboxes, "dd if=/dev/zero of=big bs=1M count=40")
    assert result.exit_code != 0
    assert "No space left" in result.output


def test_starting_endless_processes_hits_the_limit(sandboxes):
    result = run(sandboxes, "echo started; for i in $(seq 500); do sleep 9 & done; echo survived")
    assert result.output.startswith("started")
    assert "survived" not in result.output
    assert result.exit_code not in (0, None)


def test_endless_output_is_cut_to_the_most_recent_part(sandboxes):
    result = run(sandboxes, "yes | head -c 5000000; echo the end")
    assert result.exit_code == 0
    assert len(result.output) <= sandbox.MAX_OUTPUT_BYTES
    assert result.output.endswith("the end\n")


def test_output_that_is_not_text_is_still_returned(sandboxes):
    assert run(sandboxes, r"printf 'a\377b'").output == "a\ufffdb"


@pytest.mark.parametrize("dropped", ["--network=none", "--read-only", "--cap-drop=ALL"])
def test_an_unsafe_container_is_never_started(sandboxes, monkeypatch, dropped):
    original = sandbox.create_flags
    commands = []
    real_run = sandbox.run

    def without_one_control(*args):
        return [flag for flag in original(*args) if flag != dropped]

    def recording_run(*command, **kwargs):
        commands.append(command[1])
        return real_run(*command, **kwargs)

    monkeypatch.setattr(sandbox, "create_flags", without_one_control)
    monkeypatch.setattr(sandbox, "run", recording_run)
    with pytest.raises(UnsafeSandbox):
        run(sandboxes, "echo hi")
    assert "create" in commands
    assert "start" not in commands


def test_a_broken_job_still_cleans_up(sandboxes):
    job = Job("busybox", ("true",), b"this is not a tar file", SMALL)
    with pytest.raises(subprocess.CalledProcessError):
        run_job(sandboxes, "1-1", job, runtime=RUNTIME)


def test_an_orphaned_sandbox_stops_by_itself(sandboxes, monkeypatch):
    """If Airlock dies, the container must not run until someone notices."""
    monkeypatch.setattr(sandbox, "GRACE_SECONDS", 1)
    monkeypatch.setattr(sandbox, "_execute", lambda *args: pytest.fail("simulated crash"))
    monkeypatch.setattr(sandbox, "_remove", lambda name: None)
    limits = replace(SMALL, timeout_seconds=1)
    with pytest.raises(pytest.fail.Exception):
        run(sandboxes, "true", limits)
    try:
        assert sandboxes.run_ids() == {"1-1"}
        time.sleep(4)
        by_instance = f"label=airlock.instance={sandboxes.instance}"
        command = ["docker", "ps", "-q", "--filter", by_instance]
        running = subprocess.run(command, capture_output=True, text=True)  # noqa: S603
        assert running.stdout == ""
    finally:
        sandboxes.remove("1-1")
