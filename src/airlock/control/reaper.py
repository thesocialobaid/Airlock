"""Removes containers and networks left behind by runs that died.

`finally` blocks cover ordinary failures. This covers power cuts and killed
processes, so run it at startup and periodically afterwards.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Protocol

from airlock.control._process import run
from airlock.control.tickets import TicketStore


class RunResources(Protocol):
    def run_ids(self) -> set[str]: ...

    def remove(self, run_id: str) -> None:
        """Remove everything the run owns. Must succeed if it is already gone."""


def reap(store: TicketStore, resources: Iterable[RunResources]) -> None:
    """Remove every resource whose run no longer holds a lease."""
    errors: list[Exception] = []
    for resource in resources:
        # List first. A run claims its ticket before creating anything, so whatever
        # is listed here and still alive must appear in the later live_run_ids().
        found = resource.run_ids()
        for run_id in sorted(found - store.live_run_ids()):
            try:
                resource.remove(run_id)
            except Exception as error:
                errors.append(error)
    if errors:
        raise ExceptionGroup("some dead runs could not be cleaned up", errors)


@dataclass(frozen=True)
class DockerSandboxes:
    """Containers and networks of one Airlock instance, which needs its own name."""

    instance: str

    def labels(self, run_id: str) -> dict[str, str]:
        """Labels every sandbox must be created with, or it can never be reaped."""
        return {"airlock.instance": self.instance, "airlock.run_id": run_id}

    def run_ids(self) -> set[str]:
        by_instance = f"label=airlock.instance={self.instance}"
        show_run_id = '{{.Label "airlock.run_id"}}'
        listing = ("--filter", by_instance, "--format", show_run_id)
        containers = run("docker", "ps", "-a", *listing)
        networks = run("docker", "network", "ls", *listing)
        return {*containers.split(), *networks.split()}

    def remove(self, run_id: str) -> None:
        filters = [f"--filter=label={key}={value}" for key, value in self.labels(run_id).items()]
        containers = run("docker", "ps", "-aq", *filters).split()
        if containers:
            run("docker", "rm", "-f", *containers)
        networks = run("docker", "network", "ls", "-q", *filters).split()
        if networks:
            run("docker", "network", "rm", *networks)
