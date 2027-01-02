"""Builds the container images Airlock uses: `python -m airlock.control.images`."""

import hashlib
import io
import tarfile
from dataclasses import dataclass
from pathlib import Path

from airlock.control._process import run

PACKAGE = Path(__file__).parents[1]
DOCKER = Path(__file__).parents[3] / "docker"


@dataclass(frozen=True)
class Image:
    name: str
    files: tuple[Path, ...]  # everything the build uses, including the Dockerfile

    @property
    def tag(self) -> str:
        """Named after its contents, so an outdated image can never be used."""
        contents = b"".join(path.read_bytes() for path in self.files)
        return f"{self.name}:{hashlib.sha256(contents).hexdigest()[:12]}"

    def build(self) -> None:
        # Sent through a pipe, because Docker cannot read files that OneDrive manages.
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode="w") as tar:
            for path in self.files:
                contents = path.read_bytes()
                entry = tarfile.TarInfo(path.name)
                entry.size = len(contents)
                entry.mode = 0o644
                tar.addfile(entry, io.BytesIO(contents))
        run("docker", "build", "-q", "-t", self.tag, "-", stdin=archive.getvalue())


EGRESS_PROXY = Image(
    "airlock-egress", (DOCKER / "egress-proxy" / "Dockerfile", PACKAGE / "proxy" / "server.py")
)
PYTHON_CHECKS = Image(
    "airlock-checks-python",
    (DOCKER / "checks-python" / "Dockerfile", DOCKER / "checks-python" / "requirements.txt"),
)
SECRET_SCAN = Image(
    "airlock-secret-scan",
    (DOCKER / "secret-scan" / "Dockerfile", DOCKER / "secret-scan" / "gitleaks.toml"),
)

if __name__ == "__main__":
    for image in (EGRESS_PROXY, PYTHON_CHECKS, SECRET_SCAN):
        image.build()
        print(f"built {image.tag}")
