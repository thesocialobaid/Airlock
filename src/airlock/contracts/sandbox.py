"""What goes into a sandbox, and what comes out."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Limits:
    memory_mb: int = 2048
    disk_mb: int = 1024  # held in memory, so it counts towards memory_mb
    cpus: float = 2
    processes: int = 256
    timeout_seconds: int = 600


@dataclass(frozen=True)
class Job:
    """One command to run on a copy of some files.

    The image must provide `sleep` and `tar`, and must already be on this machine.
    """

    image: str
    command: tuple[str, ...]
    files: bytes  # a tar archive, unpacked into the working folder
    limits: Limits = Limits()

    def __post_init__(self) -> None:
        if not self.command:
            raise ValueError("a job needs a command")


@dataclass(frozen=True)
class Result:
    """What the runner measured. `output` is untrusted text written by the command."""

    exit_code: int | None  # None if the command was stopped for taking too long
    output: str  # the most recent part, if there was too much
    startup_ms: int

    @property
    def timed_out(self) -> bool:
        return self.exit_code is None
