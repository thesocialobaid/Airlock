"""Runs one untrusted command in a disposable, locked-down container.

Files are copied in rather than mounted, so the container shares no files with the host.
By default it runs under gVisor, which keeps the command away from the host's kernel too.
"""

import json
import logging
import subprocess
import threading
import time
import uuid
from typing import Protocol

from airlock.contracts.sandbox import Job, Limits, Result
from airlock.control._process import run
from airlock.control.reaper import DockerSandboxes

GVISOR = "runsc"
WORKSPACE = "/workspace"
MAX_OUTPUT_BYTES = 1_000_000
GRACE_SECONDS = 60

log = logging.getLogger(__name__)


class UnsafeSandbox(Exception):
    """A required control was missing before the job started, or changed while it ran."""


class Route(Protocol):
    """A private network whose only other member is an egress proxy (see `egress`)."""

    network: str
    proxy_address: str

    def violations(self, sandbox: str) -> list[str]:
        """Explain what is wrong with the network, if anything."""


def run_job(
    sandboxes: DockerSandboxes,
    run_id: str,
    job: Job,
    *,
    runtime: str = GVISOR,
    route: Route | None = None,
) -> Result:
    """Run a job and always remove its container. Blocks until the job ends.

    Claim the ticket before calling this, or the reaper may remove the container.
    Without gVisor installed this fails, unless the caller names a weaker runtime such
    as "runc". Only do that on a development machine, for tickets you wrote yourself.

    The job has no network at all unless it is given a route.
    """
    # Named in advance, so it can be removed even if `docker create` never replies.
    name = f"airlock-{run_id}-{uuid.uuid4().hex[:8]}"
    network = route.network if route else "none"
    started = time.monotonic()
    try:
        flags = create_flags(job.limits, sandboxes.labels(run_id), runtime, network)
        if route:
            flags.append(f"--add-host=egress:{route.proxy_address}")
        # The main process only waits. When it ends the container stops, so a sandbox
        # cannot outlive its time limit even if Airlock is no longer there to stop it.
        lifetime = str(job.limits.timeout_seconds + GRACE_SECONDS)
        run("docker", "create", "--name", name, *flags, job.image, "sleep", lifetime)

        _verify(name, runtime, route)
        run("docker", "start", name)
        run("docker", "exec", "-i", name, "tar", "-xf", "-", "-C", WORKSPACE, stdin=job.files)
        startup_ms = round((time.monotonic() - started) * 1000)
        exit_code, output = _execute(name, job)
        _verify(name, runtime, route)  # nobody may open the sandbox up while it runs either
        return Result(exit_code, output, startup_ms)
    finally:
        _remove(name)


def _verify(name: str, runtime: str, route: Route | None) -> None:
    """Check what Docker actually set up, not what the flags asked for."""
    (container,) = json.loads(run("docker", "container", "inspect", name))
    problems = violations(container, runtime, route.network if route else "none")
    if route:
        problems += route.violations(name)
    if problems:
        raise UnsafeSandbox("; ".join(problems))


def create_flags(
    limits: Limits, labels: dict[str, str], runtime: str, network: str = "none"
) -> list[str]:
    scratch = f"rw,exec,nosuid,nodev,mode=1777,size={limits.disk_mb}m"
    return [
        "--pull=never",
        "--init",  # cleans up zombie processes
        f"--runtime={runtime}",
        f"--network={network}",
        "--read-only",
        "--user=1000:1000",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        f"--memory={limits.memory_mb}m",
        f"--memory-swap={limits.memory_mb}m",  # the same value means no swap
        f"--cpus={limits.cpus}",
        f"--pids-limit={limits.processes}",
        f"--tmpfs={WORKSPACE}:{scratch}",
        f"--tmpfs=/tmp:{scratch}",
        "--env=HOME=/tmp",
        *(f"--label={key}={value}" for key, value in labels.items()),
    ]


def violations(container: dict, runtime: str, network: str = "none") -> list[str]:
    """Compare Docker's own description of a container with the sandbox policy.

    Written as what must be true, so a setting that is missing counts as unsafe.
    """
    host, config = container["HostConfig"], container["Config"]
    options = host.get("SecurityOpt") or []
    tmpfs = host.get("Tmpfs") or {}
    labels = config.get("Labels") or {}
    memory = host.get("Memory") or 0
    networks = (container.get("NetworkSettings") or {}).get("Networks") or {}
    user = (config.get("User") or "").split(":")[0]
    policy = {
        "must use the required runtime": host.get("Runtime") == runtime,
        "network must be off, or the run's own": host.get("NetworkMode") == network,
        "must not join another network": set(networks) == {network},
        "must not publish ports": not host.get("PortBindings")
        and host.get("PublishAllPorts") is False,
        "system files must be read-only": host.get("ReadonlyRootfs") is True,
        "must not be privileged": host.get("Privileged") is False,
        "must drop all capabilities": host.get("CapDrop") == ["ALL"],
        "must not add capabilities": not host.get("CapAdd"),
        "must only set no-new-privileges": options == ["no-new-privileges"],
        "must limit memory": memory > 0,
        "must not use swap": host.get("MemorySwap") == host.get("Memory"),
        "must limit CPU": (host.get("NanoCpus") or 0) > 0,
        "must limit processes": (host.get("PidsLimit") or 0) > 0,
        "must limit scratch space": bool(tmpfs) and all("size=" in o for o in tmpfs.values()),
        "must not share host files": container.get("Mounts") == [],
        "must not use devices": not host.get("Devices") and not host.get("DeviceRequests"),
        "must not share host processes": host.get("PidMode") == "",
        "must not share host memory": host.get("IpcMode") in ("private", "none"),
        "must not share host name": host.get("UTSMode") == "",
        "must not disable user isolation": host.get("UsernsMode") == "",
        "must not restart by itself": (host.get("RestartPolicy") or {}).get("Name") == "no",
        "must run as a numbered non-root user": user.isdecimal() and int(user) > 0,
        "must be labelled for cleanup": {"airlock.instance", "airlock.run_id"} <= labels.keys(),
    }
    return [rule for rule, holds in policy.items() if not holds]


def _execute(name: str, job: Job) -> tuple[int | None, str]:
    """Run the command, keeping only the end of its output. Exit code None: timed out."""
    command = ("docker", "exec", f"--workdir={WORKSPACE}", name, *job.command)
    tail = bytearray()

    def read() -> None:
        while chunk := process.stdout.read1(65536):
            tail.extend(chunk)
            del tail[:-MAX_OUTPUT_BYTES]

    with subprocess.Popen(  # noqa: S603
        command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT
    ) as process:
        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        try:
            exit_code = process.wait(job.limits.timeout_seconds)
        except subprocess.TimeoutExpired:
            exit_code = None
        finally:
            process.kill()  # only the local client; removing the container ends the command
            reader.join()
    return exit_code, tail.decode(errors="replace")


def _remove(name: str) -> None:
    """Remove the container. On failure leave it to the reaper, and keep the result."""
    try:
        run("docker", "rm", "-f", name)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
        log.warning("could not remove %s, leaving it to the reaper: %s", name, error)
