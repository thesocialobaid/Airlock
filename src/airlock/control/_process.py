"""Runs the trusted command-line tools the control plane depends on."""

import os
import subprocess
from collections.abc import Mapping

TIMEOUT_SECONDS = 120


def run(*command: str, stdin: bytes = b"", env: Mapping[str, str] | None = None) -> str:
    """Run a command and return its output as text, without surrounding whitespace."""
    return run_bytes(*command, stdin=stdin, env=env).decode().strip()


def run_bytes(*command: str, stdin: bytes = b"", env: Mapping[str, str] | None = None) -> bytes:
    """Run a command without a shell and return its output. Raises if it fails."""
    done = subprocess.run(  # noqa: S603
        command,
        input=stdin,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0", **(env or {})},
        capture_output=True,
        check=True,
        timeout=TIMEOUT_SECONDS,
    )
    return done.stdout
