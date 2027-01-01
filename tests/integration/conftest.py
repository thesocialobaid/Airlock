import subprocess

import pytest


@pytest.fixture(scope="session", autouse=True)
def busybox():
    """The sandbox runner never downloads images, so the tests must have this one ready."""
    found = subprocess.run(["docker", "image", "inspect", "busybox"], capture_output=True)  # noqa: S607
    if found.returncode:
        subprocess.run(["docker", "pull", "-q", "busybox"], check=True)  # noqa: S607
