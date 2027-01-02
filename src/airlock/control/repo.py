"""The control plane's own copy of a repository, which is never checked out."""

import io
import os
import subprocess
import tarfile
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from airlock.control._process import run_bytes

REGULAR, EXECUTABLE, SYMLINK = "100644", "100755", "120000"
SUBMODULE = "160000"
NOTHING = "0" * 40  # how Git writes that a path did not exist


class BadPatch(Exception):
    """The patch does not apply. The message is Git's, and may quote the patch."""


@dataclass(frozen=True)
class File:
    mode: str
    sha: str
    size: int


Files = dict[str, File]


@dataclass(frozen=True)
class Change:
    """One path that differs between two commits. None means it did not exist."""

    path: str
    old_mode: str | None
    new_mode: str | None
    old_sha: str | None
    new_sha: str | None

    @property
    def is_file(self) -> bool:
        """Whether both sides have contents to read, which a submodule does not."""
        return SUBMODULE not in (self.old_mode, self.new_mode)


@dataclass(frozen=True)
class ControlRepo:
    """The control plane's own bare clone. Repository code is never checked out here."""

    path: Path
    remote: str

    def commit_patch(self, base_sha: str, patch: bytes, ticket_id: int) -> str:
        """Commit a patch without a working tree. The same input gives the same SHA."""
        date = f"{self._git('show', '-s', '--format=%ct', base_sha)} +0000"
        with tempfile.TemporaryDirectory() as folder:
            env = {"GIT_INDEX_FILE": str(Path(folder) / "index")}
            for role in ("AUTHOR", "COMMITTER"):
                env[f"GIT_{role}_NAME"] = "Airlock"
                env[f"GIT_{role}_EMAIL"] = "airlock@localhost"
                env[f"GIT_{role}_DATE"] = date
            self._git("read-tree", base_sha, env=env)
            try:
                self._git("apply", "--cached", "--whitespace=nowarn", "-", stdin=patch, env=env)
            except subprocess.CalledProcessError as error:
                raise BadPatch(error.stderr.decode(errors="replace")) from None
            tree = self._git("write-tree", env=env)
            message = f"Resolve ticket #{ticket_id}"
            return self._git("commit-tree", tree, "-p", base_sha, "-m", message, env=env)

    def files(self, commit_sha: str) -> Files:
        """List what a commit contains. Submodules are left out."""
        listing = self._git_bytes("ls-tree", "-r", "-l", "-z", commit_sha)
        files = {}
        for line in listing.split(b"\0")[:-1]:
            details, path = line.split(b"\t", 1)
            mode, kind, sha, size = details.decode().split()
            if kind == "blob":
                files[path.decode(errors="surrogateescape")] = File(mode, sha, int(size))
        return files

    def changes(self, old_sha: str, new_sha: str) -> list[Change]:
        """List every path that differs. A renamed file counts as removed and added."""
        listing = self._git_bytes("diff-tree", "-r", "-z", "--no-renames", old_sha, new_sha)
        parts = listing.split(b"\0")[:-1]
        found = []
        for details, path in zip(parts[::2], parts[1::2], strict=True):
            old_mode, new_mode, old, new, _ = details.decode().removeprefix(":").split()
            found.append(
                Change(
                    path.decode(errors="surrogateescape"),
                    old_mode=old_mode if old != NOTHING else None,
                    new_mode=new_mode if new != NOTHING else None,
                    old_sha=old if old != NOTHING else None,
                    new_sha=new if new != NOTHING else None,
                )
            )
        return found

    def archive(self, files: Files, changed: Mapping[str, bytes] | None = None) -> bytes:
        """Pack files as a tar archive, replacing or adding those in `changed`.

        `git archive` is not used, because a patch can add a .gitattributes file that
        makes it leave things out.
        """
        changed = changed or {}
        contents = self.read({file.sha for file in files.values()})
        files = files | {path: File(REGULAR, "", 0) for path in changed if path not in files}
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode="w", format=tarfile.GNU_FORMAT) as tar:
            for path, file in sorted(files.items()):
                entry = tarfile.TarInfo(path)
                data = changed[path] if path in changed else contents[file.sha]
                if file.mode == SYMLINK:
                    entry.type = tarfile.SYMTYPE
                    entry.linkname = data.decode(errors="surrogateescape")
                    tar.addfile(entry)
                    continue
                entry.size = len(data)
                entry.mode = 0o755 if file.mode == EXECUTABLE else 0o644
                tar.addfile(entry, io.BytesIO(data))
        return archive.getvalue()

    def sizes(self, shas: set[str]) -> dict[str, int]:
        wanted = "".join(f"{sha}\n" for sha in shas).encode()
        listing = self._git("cat-file", "--batch-check", stdin=wanted)
        return {sha: int(size) for sha, _, size in map(str.split, listing.splitlines())}

    def read(self, shas: set[str]) -> dict[str, bytes]:
        wanted = sorted(shas)
        reply = io.BytesIO(
            self._git_bytes("cat-file", "--batch", stdin="".join(f"{s}\n" for s in wanted).encode())
        )
        contents = {}
        for sha in wanted:
            size = int(reply.readline().split()[2])
            contents[sha] = reply.read(size)
            reply.read(1)  # the newline after each file
        return contents

    def remote_head(self, branch: str) -> str | None:
        line = self._git("ls-remote", self.remote, f"refs/heads/{branch}")
        return line.split()[0] if line else None

    def push(self, branch: str, commit_sha: str, expected: str | None) -> None:
        """Move the branch only if it is still at `expected` (None: does not exist)."""
        ref = f"refs/heads/{branch}"
        lease = f"--force-with-lease={ref}:{expected or ''}"
        self._git("push", lease, self.remote, f"{commit_sha}:{ref}")

    def _git(self, *args: str, stdin: bytes = b"", env: dict[str, str] | None = None) -> str:
        return self._git_bytes(*args, stdin=stdin, env=env).decode().strip()

    def _git_bytes(
        self, *args: str, stdin: bytes = b"", env: dict[str, str] | None = None
    ) -> bytes:
        no_hooks = f"core.hooksPath={os.devnull}"
        command = ("git", "-C", str(self.path), "-c", no_hooks, *args)
        return run_bytes(*command, stdin=stdin, env=env)
