"""A small repository for tests, and ways to write patches for it."""

import subprocess

from airlock.control.repo import ControlRepo

FILES = {
    "calc.py": "def add(a, b):\n    return a - b\n",
    "tests/test_calc.py": "original tests\n",
    "pyproject.toml": "original settings\n",
}


def git(folder, *args, stdin=None):
    who = ("-c", "user.name=t", "-c", "user.email=t@t", "-c", "core.autocrlf=false")
    done = subprocess.run(  # noqa: S603
        ["git", "-C", str(folder), *who, *args],  # noqa: S607
        check=True, capture_output=True, input=stdin,
    )  # fmt: skip
    return done.stdout


class Project:
    """A repository on disk, and the patches someone might write for it."""

    def __init__(self, folder):
        self.folder = folder
        folder.mkdir()
        git(folder, "init", "-q")
        self.write(FILES)
        self.base = self.commit()
        self.repo = ControlRepo(folder / ".git", remote="unused")

    def write(self, files):
        for name, text in files.items():
            path = self.folder / name
            if text is None:
                path.unlink()
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(text.encode())

    def commit(self):
        git(self.folder, "add", "-A")
        git(self.folder, "commit", "-q", "-m", "x")
        return git(self.folder, "rev-parse", "HEAD").decode().strip()

    def patch(self, files):
        self.write(files)
        git(self.folder, "add", "-A")
        patch = git(self.folder, "diff", "--cached", "--binary", self.base)
        git(self.folder, "reset", "-q", "--hard", self.base)
        return patch


def new_file(path, mode, line):
    return (
        f"diff --git a/{path} b/{path}\nnew file mode {mode}\n--- /dev/null\n+++ b/{path}\n"
        f"@@ -0,0 +1 @@\n+{line}\n"
    )
