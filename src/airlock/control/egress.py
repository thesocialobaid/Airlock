"""Gives one sandbox a single, guarded way out to the model API.

Each run gets a private network with no internet access and no route to the host. The
only other member is a proxy, which decides what may pass (see `airlock.proxy.server`).
"""

import hashlib
import io
import json
import logging
import subprocess
import tarfile
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from airlock.contracts.sandbox import Limits
from airlock.control._process import run
from airlock.control.reaper import DockerSandboxes
from airlock.control.sandbox import GVISOR, create_flags

# The one place the proxy may send requests. Changing it needs a code review.
MODEL_API = "https://api.anthropic.com"

IMAGE_FILES = (
    Path(__file__).parents[3] / "docker" / "egress-proxy" / "Dockerfile",
    Path(__file__).parents[1] / "proxy" / "server.py",
)
PROXY_LIMITS = Limits(memory_mb=256, disk_mb=16, cpus=1, processes=128)
FOLDER = "/workspace"
ISOLATED = "com.docker.network.bridge.gateway_mode_ipv4"

# Hands over the settings through a pipe, then waits until the proxy answers. The key is
# never in a flag, an environment variable or an image, where `docker inspect` shows it.
HAND_OVER = f"""
import os, socket, sys, time
draft = "{FOLDER}/config.tmp"
with open(os.open(draft, os.O_WRONLY | os.O_CREAT, 0o600), "w") as file:
    file.write(sys.stdin.read())
os.rename(draft, "{FOLDER}/config.json")
for _ in range(200):
    try:
        socket.create_connection(("127.0.0.1", 8080), 1).close()
        break
    except OSError:
        time.sleep(0.05)
else:
    sys.exit("the proxy did not start")
"""

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Egress:
    """What one run may use."""

    api_key: str = field(repr=False)
    models: tuple[str, ...]
    token_limit: int


@dataclass(frozen=True)
class EgressReport:
    """What the proxy saw. Any refusal is worth a look: it may be an attack."""

    requests: int
    refused: int
    tokens_in: int
    tokens_out: int
    reasons: list[str]


@dataclass(frozen=True)
class ProxyRoute:
    network: str
    proxy: str
    proxy_address: str

    def violations(self, sandbox: str) -> list[str]:
        (network,) = json.loads(run("docker", "network", "inspect", self.network))
        return network_violations(network, {self.proxy, sandbox})

    def report(self) -> EgressReport:
        """Read the totals. Call this before the route closes."""
        text = run("docker", "exec", self.proxy, "cat", f"{FOLDER}/report.json")
        return EgressReport(**json.loads(text))


def network_violations(network: dict, members: set[str]) -> list[str]:
    """Compare Docker's own description of a run's network with the egress policy."""
    options = network.get("Options") or {}
    present = {member.get("Name") for member in (network.get("Containers") or {}).values()}
    policy = {
        "the run's network must have no internet access": network.get("Internal") is True,
        "the run's network must not reach the host": options.get(ISOLATED) == "isolated",
        "the run's network must not use IPv6": network.get("EnableIPv6") is False,
        "only the sandbox and its proxy may join": present <= members,
    }
    return [rule for rule, holds in policy.items() if not holds]


@contextmanager
def open_route(
    sandboxes: DockerSandboxes,
    run_id: str,
    egress: Egress,
    *,
    lifetime_seconds: int,
    runtime: str = GVISOR,
) -> Iterator[ProxyRoute]:
    """Start a proxy for one run, and always remove it and its network afterwards."""
    name = f"airlock-egress-{run_id}-{uuid.uuid4().hex[:8]}"
    labels = sandboxes.labels(run_id)
    try:
        label_flags = (f"--label={key}={value}" for key, value in labels.items())
        isolation = ("--internal", f"--opt={ISOLATED}=isolated")
        run("docker", "network", "create", *isolation, *label_flags, name)

        flags = create_flags(PROXY_LIMITS, labels, runtime, network="bridge")
        command = ("python", "/app/server.py", str(lifetime_seconds), FOLDER)
        run("docker", "create", "--name", name, *flags, image(), *command)
        run("docker", "network", "connect", name, name)
        run("docker", "start", name)
        settings = {
            "api_key": egress.api_key,
            "upstream": MODEL_API,
            "models": egress.models,
            "token_limit": egress.token_limit,
        }
        stdin = json.dumps(settings).encode()
        run("docker", "exec", "-i", name, "python", "-c", HAND_OVER, stdin=stdin)

        show_address = f'{{{{(index .NetworkSettings.Networks "{name}").IPAddress}}}}'
        address = run("docker", "inspect", name, "--format", show_address)
        yield ProxyRoute(network=name, proxy=name, proxy_address=address)
    finally:
        for command in (("rm", "-f", name), ("network", "rm", "-f", name)):
            try:
                run("docker", *command)
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
                log.warning("could not remove %s, leaving it to the reaper: %s", name, error)


def image() -> str:
    """Name the image after its contents, so an outdated proxy can never be used."""
    contents = b"".join(path.read_bytes() for path in IMAGE_FILES)
    return f"airlock-egress:{hashlib.sha256(contents).hexdigest()[:12]}"


def build_image() -> None:
    """Build the proxy image. Run this after installing or updating Airlock."""
    # Sent through a pipe, because Docker cannot read files that OneDrive manages.
    files = io.BytesIO()
    with tarfile.open(fileobj=files, mode="w") as tar:
        for path in IMAGE_FILES:
            entry = tarfile.TarInfo(path.name)
            entry.size = path.stat().st_size
            entry.mode = 0o644
            tar.addfile(entry, io.BytesIO(path.read_bytes()))
    run("docker", "build", "-q", "-t", image(), "-", stdin=files.getvalue())


if __name__ == "__main__":
    build_image()
    print(f"built {image()}")
