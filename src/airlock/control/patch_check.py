"""Decides whether a patch is safe to push. It reads the patch and never runs it.

A push can start GitHub Actions and cannot be taken back, so this happens first. It
compares the files before and after the patch rather than the text of the patch, which
can be made to hide things.

No scanner can recognise every disguise. What protects Airlock's own key is that no
sandbox ever holds it, so the Coder has nothing to disguise.
"""

import json
import re
import secrets
import string
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from enum import IntEnum
from fnmatch import fnmatchcase

from airlock.contracts.sandbox import Job, Limits, Result
from airlock.control.characters import is_invisible
from airlock.control.checks import Outcome
from airlock.control.disguises import joined, random_looking
from airlock.control.repo import EXECUTABLE, REGULAR, BadPatch, Change, ControlRepo
from airlock.control.sandbox import MAX_OUTPUT_BYTES

MAX_PATCH_BYTES = 1_000_000
MAX_SCAN_BYTES = 10_000_000
MAX_SECRETS = 200
TOO_MANY = "contains too many possible secrets to list"
PIECE_BYTES, OVERLAP_BYTES = 24_000, 8_000  # longer secrets than the overlap may be missed
SCAN_LIMITS = Limits(memory_mb=1024, disk_mb=256, cpus=1, processes=128, timeout_seconds=60)
# `--ignore-gitleaks-allow`: otherwise a comment in the patch could switch the scanner off.
SCAN = (
    "sh", "-c",
    "gitleaks dir . --config /etc/gitleaks.toml --ignore-gitleaks-allow --redact=0 --exit-code 0"
    " --no-banner --report-format json --report-path /tmp/report.json >/tmp/log 2>&1"
    " && cat /tmp/report.json",
)  # fmt: skip
# These match by how random the text looks, not by a known format, so they can be wrong.
GUESSES = {"generic-api-key", "jwt", "curl-auth-header", "curl-auth-user"}

# A ticket may really need one of these, so a person decides. Written in lower case.
SENSITIVE_FILES = {
    "can run on GitHub, or change who must approve": (".github/*", "codeowners"),
    "can run in another CI system": (
        ".gitlab-ci.yml", ".circleci/*", ".buildkite/*", ".travis.yml", "azure-pipelines.yml",
        "jenkinsfile",
    ),
    "can hide changes in a review, or add other repositories": (".gitattributes", ".gitmodules"),
    "can run on a developer's computer": (
        ".vscode/*", ".idea/*", ".devcontainer/*", ".husky/*", ".pre-commit-config.yaml", ".envrc",
    ),
    "gives instructions to AI agents": (
        "claude*.md", "agents.md", "gemini.md", ".claude/*", ".cursor/*", ".cursorrules",
        ".mcp.json",
    ),
    "can add or change dependencies": (
        "*requirements*.txt", "*requirements*.in", "pyproject.toml", "setup.py", "setup.cfg",
        "pipfile", "*.lock", "environment.yml", "package.json", "package-lock.json",
        "npm-shrinkwrap.json", "pnpm-lock.yaml", ".npmrc", ".yarnrc*", "pip.conf", "go.mod",
        "go.sum", "cargo.toml", "gemfile", "pom.xml", "build.gradle*", "composer.json",
        "dockerfile*", "*.dockerfile", "docker-compose*.yml", "compose*.yml",
    ),
}  # fmt: skip


class Severity(IntEnum):
    NEEDS_PERSON = 1
    MUST_FIX = 2


@dataclass(frozen=True)
class Problem:
    path: str
    line: int | None
    rule: str
    severity: Severity

    def __str__(self) -> str:
        place = f"{self.path}:{self.line}" if self.line else self.path
        return f"{place}: {self.rule}"


@dataclass(frozen=True)
class Verdict:
    """Applies to one exact commit. Never contains a secret, only where it is."""

    commit_sha: str | None
    problems: tuple[Problem, ...] = ()

    @property
    def outcome(self) -> Outcome:
        if not self.problems:
            return Outcome.PASSED
        # Fix what can be fixed first, so a person is only asked about a clean patch.
        worst = max(problem.severity for problem in self.problems)
        return Outcome.FAILED if worst is Severity.MUST_FIX else Outcome.NEEDS_PERSON

    def feedback(self) -> str:
        shown = [str(problem) for problem in self.problems[:50]]
        if hidden := len(self.problems) - len(shown):
            shown.append(f"and {hidden} more")
        return "\n".join(shown)


class ScannerBroken(Exception):
    """The scanner missed a secret that was planted for it, so its answer means nothing."""


@dataclass(frozen=True)
class PatchCheck:
    repo: ControlRepo
    image: str
    execute: Callable[[Job], Result]  # runs one job in a fresh sandbox

    def check(self, ticket_id: int, base_sha: str, patch: bytes) -> Verdict:
        """Judge a patch. Raises only if Airlock itself has a problem."""
        if problem := _refuse_unread(patch):
            return Verdict(None, (problem,))
        try:
            commit_sha = self.repo.commit_patch(base_sha, patch, ticket_id)
        except BadPatch:
            return Verdict(None, (_must_fix("the patch", "does not apply"),))

        changes = self.repo.changes(base_sha, commit_sha)
        problems = [problem for change in changes for problem in _file_problems(change)]
        readable = [change for change in changes if change.is_file]
        shas = {sha for change in readable for sha in (change.old_sha, change.new_sha) if sha}
        if sum(self.repo.sizes(shas).values()) > MAX_SCAN_BYTES:
            problems.append(_needs_person("the patch", "changes files too big to scan"))
            return Verdict(commit_sha, tuple(problems))

        contents = self.repo.read(shas)
        for change in readable:
            if change.new_sha:
                old = contents[change.old_sha] if change.old_sha else None
                problems += _text_problems(change.path, old, contents[change.new_sha])
        if readable:
            problems += self._secrets(readable, contents)
        problems.sort(key=lambda problem: (-problem.severity, problem.path, problem.line or 0))
        return Verdict(commit_sha, tuple(dict.fromkeys(problems)))

    def _secrets(self, changes: list[Change], contents: dict[str, bytes]) -> list[Problem]:
        """Scan the changed files. Secrets that were already in them are not reported."""
        # Files are numbered, because Gitleaks skips some names, such as node_modules.
        pieces, places, rebuilt = {}, {}, {}
        for number, change in enumerate(changes):
            for side, sha in (("old", change.old_sha), ("new", change.new_sha)):
                if sha is None:
                    continue
                for first_line, piece in _pieces(contents[sha]):
                    name = f"{side}/{number}-{first_line}-{len(pieces)}"
                    pieces[name] = piece
                    if side == "new":
                        places[name] = (change.path, first_line)
                for whole in joined(contents[sha].decode(errors="replace")):
                    for _, piece in _pieces(whole.text.encode()):
                        name = f"{side}/{number}-joined-{len(pieces)}"
                        pieces[name] = piece
                        if side == "new":
                            rebuilt[name] = (change, whole)
        letters = string.ascii_letters + string.digits
        planted = "ghp_" + "".join(secrets.choice(letters) for _ in range(36))
        pieces["planted"] = f"token = '{planted}'\n".encode()

        result = self.execute(Job(self.image, SCAN, self.repo.archive({}, pieces), SCAN_LIMITS))
        if result.timed_out:
            return [_needs_person("the patch", "took too long to scan for secrets")]
        if len(result.output.encode()) >= MAX_OUTPUT_BYTES:
            return [_must_fix("the patch", TOO_MANY)]
        try:
            found = json.loads(result.output)
        except ValueError:
            # Not shown or chained: the output may contain a secret.
            raise ScannerBroken(f"no report, exit code {result.exit_code}") from None
        if planted not in {item["Secret"] for item in found}:
            raise ScannerBroken("it did not find the planted secret")

        known = {item["Secret"] for item in found if item["File"].startswith("old/")}
        whole = {item["Secret"] for item in found if item["File"] in places} - known
        split = {
            item["Secret"]
            for item in found
            if item["File"] in rebuilt and item["RuleID"] not in GUESSES
        }
        # Joining can also add text to a secret that was already seen as it is.
        split = {text for text in split if not any(seen in text for seen in known | whole)}
        new = whole | split
        if len(new) > MAX_SECRETS:
            return [_must_fix("the patch", TOO_MANY)]
        # A piece can end in the middle of an old secret, which then looks like a new one.
        old = [contents[change.old_sha] for change in changes if change.old_sha]
        new = {secret for secret in new if not any(secret.encode() in data for data in old)}
        problems = []
        for item in found:
            if item["Secret"] not in new:
                continue
            if item["File"] in rebuilt and item["Secret"] in split:
                change, file = rebuilt[item["File"]]
                text = f"has pieces that together look like a secret ({item['RuleID']})"
                place, line = _printable(change.path), file.line_of(item["Secret"])
                problems.append(Problem(place, line, text, Severity.NEEDS_PERSON))
            if item["File"] not in places:
                continue
            (path, first_line), rule = places[item["File"]], item["RuleID"]
            line = first_line + item["StartLine"] - 2  # each piece starts with an extra line
            if rule in GUESSES:
                text, severity = f"may contain a secret ({rule})", Severity.NEEDS_PERSON
            else:
                text, severity = f"contains a secret ({rule})", Severity.MUST_FIX
            problems.append(Problem(_printable(path), line, text, severity))
        return problems


def _pieces(data: bytes) -> Iterator[tuple[int, bytes]]:
    """Cut a file into overlapping pieces, each with the number of its first line.

    Gitleaks reads large files in parts and misses a secret that crosses from one part to
    the next. It also skips files that start like a binary file, hence the empty line.
    """
    line = 1
    for start in range(0, max(len(data) - OVERLAP_BYTES, 1), PIECE_BYTES - OVERLAP_BYTES):
        yield line, b"\n" + data[start : start + PIECE_BYTES]
        line += data.count(b"\n", start, start + PIECE_BYTES - OVERLAP_BYTES)


def _refuse_unread(patch: bytes) -> Problem | None:
    """Patches that could become far bigger than they look once they are applied."""
    if len(patch) > MAX_PATCH_BYTES:
        return _must_fix("the patch", "is too big")
    if re.search(rb"^GIT binary patch", patch, re.MULTILINE):
        return _needs_person("the patch", "contains a binary file, which cannot be reviewed")
    if re.search(rb"^copy from ", patch, re.MULTILINE):
        return _must_fix("the patch", "copies files: include their contents instead")
    return None


def _file_problems(change: Change) -> list[Problem]:
    path = change.path.lower()
    problems = [
        _needs_person(change.path, reason)
        for reason, patterns in SENSITIVE_FILES.items()
        if any(fnmatchcase(f"/{path}", f"*/{pattern}") for pattern in patterns)
    ]
    if change.new_mode not in (None, REGULAR, EXECUTABLE):
        problems.append(_needs_person(change.path, "points to another file or repository"))
    return problems


def _text_problems(path: str, old: bytes | None, new: bytes) -> list[Problem]:
    text = _as_text(new)
    if text is None:
        if old is not None and _as_text(old) is None:
            return []  # it could not be read before either
        return [_needs_person(path, "is not readable text")]
    before = _as_text(old or b"") or ""
    lines_before = set(before.split("\n"))
    problems, random_lines = [], []
    for number, line in enumerate(text.split("\n"), start=1):
        if line in lines_before:
            continue
        if any(_hidden(char) for char in line):
            problems.append(_must_fix(path, "contains an invisible character", number))
        if any(found not in before for found in random_looking(line)):
            random_lines.append(number)
    if random_lines:  # reported once, as a file of checksums has one on every line
        rule = "contains random-looking text, which may be a secret in disguise"
        if len(random_lines) > 1:
            rule += f" (on {len(random_lines)} lines)"
        problems.append(_needs_person(path, rule, random_lines[0]))
    return problems


def _hidden(char: str) -> bool:
    # Allowed: form feeds and carriage returns, a mark that some editors put at the start
    # of a file, and the one that turns a symbol into an emoji.
    return char not in "\t\r\f\ufeff\ufe0f" and is_invisible(char)


def _as_text(data: bytes) -> str | None:
    try:
        return data.decode()
    except UnicodeDecodeError:
        return None


def _must_fix(path: str, rule: str, line: int | None = None) -> Problem:
    return Problem(_printable(path), line, rule, Severity.MUST_FIX)


def _needs_person(path: str, rule: str, line: int | None = None) -> Problem:
    return Problem(_printable(path), line, rule, Severity.NEEDS_PERSON)


def _printable(path: str) -> str:
    """A path comes from the patch, so it may contain anything."""
    return "".join(char if char.isprintable() else "?" for char in path)
