"""Decides whether a patch works, by running the repository's own checks on it.

The cheapest checks run first, each in a fresh sandbox with no network. The Coder's word
counts for nothing, and neither does an exit code alone: code under test can end the
test run early and still return 0. So every test that passed on the original code must
be seen to pass again, and a planted test must be seen to fail.

Code under test shares a process with the test runner, so a patch that finds the planted
test could still forge the results. The Reviewer and a person are there to catch that.
"""

import argparse
import hashlib
import json
import secrets
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Collection
from dataclasses import asdict, dataclass, field, replace
from enum import StrEnum
from fnmatch import fnmatchcase
from pathlib import Path

from airlock.contracts.sandbox import Job, Limits, Result
from airlock.control._process import run
from airlock.control.images import PYTHON_CHECKS
from airlock.control.pytest_output import PYTEST, PlantedTest, SuiteResult, errors_only
from airlock.control.reaper import DockerSandboxes
from airlock.control.repo import ControlRepo, Files
from airlock.control.sandbox import GVISOR, run_job

FEEDBACK_CHARS = 8_000  # the Coder pays for every token it reads
MAX_NAMED_TESTS = 20  # more failures than this are neither bad luck nor quick to rerun
FLAKY_TRIES = 3


@dataclass(frozen=True)
class Stage:
    name: str
    command: tuple[str, ...]
    reads_tests: bool = False  # the output ends with pytest's `-rpfE` summary
    tests: tuple[str, ...] = ()  # run only these

    def only(self, tests: Collection[str]) -> "Stage":
        return replace(self, tests=tuple(sorted(tests)))


@dataclass(frozen=True)
class Plan:
    """How to check one repository. Comes from Airlock's settings, never from the patch.

    The image must be named after its contents, because results are remembered by name.
    """

    image: str
    stages: tuple[Stage, ...]  # cheapest first
    limits: Limits = Limits()
    # A patch may add tests, but the original version of an existing one is what counts.
    tests: tuple[str, ...] = ("tests/*", "test_*.py", "*_test.py")
    # Files that can switch checks off. Only the original versions are ever used.
    settings: tuple[str, ...] = (
        "conftest.py", "pytest.ini", ".pytest.ini", "pytest.toml", ".pytest.toml", "tox.ini",
        "setup.cfg", "pyproject.toml", "ruff.toml", ".ruff.toml", "sitecustomize.py",
        "usercustomize.py",
    )  # fmt: skip
    max_files: int = 5_000
    max_bytes: int = 50_000_000
    max_patch_bytes: int = 1_000_000
    retry_first_after_seconds: float = 10  # below this, running everything is as quick


PYTHON_STAGES = (
    Stage("lint", ("ruff", "check", "--no-cache", ".")),
    Stage("tests", PYTEST, reads_tests=True),
)


class Outcome(StrEnum):
    PASSED = "passed"
    FAILED = "failed"  # the Coder may try again
    NEEDS_PERSON = "needs_person"  # trying again cannot help


@dataclass(frozen=True)
class StageTime:
    name: str
    seconds: float
    startup_ms: int
    exit_code: int | None


@dataclass(frozen=True)
class Report:
    outcome: Outcome
    reason: str = ""
    commit_sha: str | None = None
    failed_tests: tuple[str, ...] = ()
    edited: tuple[str, ...] = ()  # the patch's versions of these files were not used
    already_failing: tuple[str, ...] = ()  # before the patch too, so it may affect these unseen
    flaky: tuple[str, ...] = ()  # failed at first, but fail at random without the patch too
    tamper_checked: bool = False  # a planted test failed, as it should
    stages: tuple[StageTime, ...] = ()
    output: str = field(default="", repr=False)  # untrusted

    def feedback(self) -> str:
        """What to show the Coder, or a person, after a failure."""
        return f"{self.reason}\n\n{self.output[-FEEDBACK_CHARS:]}".strip()


@dataclass(frozen=True)
class Baseline:
    """How a stage went on the original code."""

    exit_code: int | None
    seconds: float
    tests: SuiteResult

    def usable(self, stage: Stage) -> bool:
        if stage.reads_tests:  # pytest returns 1 when it ran normally and a test failed
            return self.exit_code in (0, 1) and bool(self.tests.passed)
        return self.exit_code is not None


@dataclass(frozen=True)
class Checker:
    repo: ControlRepo
    plan: Plan
    baselines: Path  # a folder that remembers how each original version behaved
    execute: Callable[[Job], Result]  # runs one job in a fresh sandbox

    def prepare(self, base_sha: str) -> str | None:
        """Test the original code. Returns why it cannot be checked, if it cannot.

        Call this before starting the Coder, so no tokens are spent on a hopeless ticket.
        """
        files = self.repo.files(base_sha)
        if problem := self._too_big(files):
            return f"the repository is {problem}"
        for stage in self.plan.stages:
            if not self._baseline(stage, base_sha, files).usable(stage):
                return f"{stage.name} cannot run on the original code"
        return None

    def check(
        self, ticket_id: int, base_sha: str, patch: bytes, failed_before: Collection[str] = ()
    ) -> Report:
        """Judge a patch. Raises only if Airlock itself has a problem, such as no Docker.

        `failed_before` is the `failed_tests` of the previous try, if there was one.
        """
        if problem := self.prepare(base_sha):
            return Report(Outcome.NEEDS_PERSON, problem)
        if len(patch) > self.plan.max_patch_bytes:
            return Report(Outcome.FAILED, "the patch is too big")
        try:
            commit_sha = self.repo.commit_patch(base_sha, patch, ticket_id)
        except subprocess.CalledProcessError as error:
            if "apply" not in error.cmd:
                raise
            reason = "the patch does not apply"
            return Report(Outcome.FAILED, reason, output=error.stderr.decode(errors="replace"))
        original, patched = self.repo.files(base_sha), self.repo.files(commit_sha)
        if problem := self._too_big(patched):
            return Report(Outcome.FAILED, f"with this patch the repository is {problem}")
        files, edited = self._restore(original, patched)
        return _Run(self, base_sha, original, files, commit_sha, edited).judge(failed_before)

    def _too_big(self, files: Files) -> str | None:
        size = sum(file.size for file in files.values())
        if len(files) <= self.plan.max_files and size <= self.plan.max_bytes:
            return None
        return f"too big: {len(files)} files, {size / 1e6:.0f} MB"

    def _restore(self, original: Files, patched: Files) -> tuple[Files, tuple[str, ...]]:
        """Put back the original tests and settings. Also returns which ones were edited."""
        settings = {path for path in patched if _matches(path, self.plan.settings)}
        keep = {
            path: file
            for path, file in original.items()
            if _matches(path, self.plan.settings + self.plan.tests)
        }
        folders = {parent for path in keep for parent in _parents(path)}
        files = {
            path: file
            for path, file in patched.items()
            # Nothing may take the place of an original file, or of a folder it is in.
            if path not in settings | folders and not any(p in keep for p in _parents(path))
        }
        edited = {path for path, file in keep.items() if patched.get(path) != file}
        edited |= settings - original.keys()
        # A file name can contain bytes that are not text, which could not be printed.
        return files | keep, tuple(sorted(p.encode(errors="replace").decode() for p in edited))

    def _baseline(self, stage: Stage, base_sha: str, files: Files) -> Baseline:
        """Test the original code once per version, and remember the result."""
        command = (*stage.command, *stage.tests)
        question = (base_sha, self.plan.image, command, asdict(self.plan.limits))
        key = hashlib.sha256(json.dumps(question).encode()).hexdigest()
        saved = self.baselines / f"{key}.json"
        if saved.exists():
            data = json.loads(saved.read_text(encoding="utf-8"))
            tests = SuiteResult(frozenset(data["passed"]), frozenset(data["failed"]))
            return Baseline(data["exit_code"], data["seconds"], tests)

        result, seconds = self._execute(stage, files)
        baseline = Baseline(result.exit_code, seconds, SuiteResult.read(result.output))
        if baseline.usable(stage):  # a bad result may be a passing problem, so try again
            data = {
                "exit_code": baseline.exit_code,
                "seconds": seconds,
                "passed": sorted(baseline.tests.passed),
                "failed": sorted(baseline.tests.failed),
            }
            self._save(saved, data)
        return baseline

    def _flaky(self, stage: Stage, base_sha: str, files: Files, names: set[str]) -> set[str]:
        """Find which tests fail at random on the original code, and remember them."""
        key = hashlib.sha256(json.dumps((base_sha, self.plan.image)).encode()).hexdigest()
        saved = self.baselines / f"{key}.flaky.json"
        known = set(json.loads(saved.read_text(encoding="utf-8"))) if saved.exists() else set()
        passed, failed = set(), set()
        for _ in range(FLAKY_TRIES):
            undecided = names - known - (passed & failed)
            if not undecided:
                break
            result, _ = self._execute(stage.only(undecided), files)
            tests = SuiteResult.read(result.output)
            passed |= tests.passed
            failed |= tests.failed
        if found := (names & passed & failed) - known:
            known |= found
            self._save(saved, sorted(known))
        return names & known

    def _save(self, path: Path, data: object) -> None:
        self.baselines.mkdir(parents=True, exist_ok=True)
        draft = self.baselines / f"{uuid.uuid4().hex}.tmp"
        draft.write_text(json.dumps(data), encoding="utf-8")
        draft.replace(path)

    def _execute(
        self, stage: Stage, files: Files, planted: PlantedTest | None = None
    ) -> tuple[Result, float]:
        changed = {}
        if planted:
            sha = files[planted.path].sha
            changed[planted.path] = planted.added_to(self.repo.read({sha})[sha])
        archive = self.repo.archive(files, changed)
        command = (*stage.command, *stage.tests)
        job = Job(self.plan.image, command, archive, self.plan.limits)
        started = time.monotonic()
        result = self.execute(job)
        return result, round(time.monotonic() - started, 2)


class _Run:
    """One patch going through the stages."""

    def __init__(
        self,
        checker: Checker,
        base_sha: str,
        original: Files,
        files: Files,
        commit_sha: str,
        edited: tuple[str, ...],
    ) -> None:
        self._checker = checker
        self._base_sha = base_sha
        self._original = original
        self._files = files
        self._commit_sha = commit_sha
        self._edited = edited
        self._already_failing: list[str] = []
        self._random: set[str] = set()  # known to fail at random without the patch
        self._flaky: set[str] = set()  # of those, the ones that failed here and then passed
        self._tamper_checked = False
        self._times: list[StageTime] = []

    def judge(self, failed_before: Collection[str]) -> Report:
        for stage in self._checker.plan.stages:
            if stage.reads_tests and (first := self._retry_first(stage, failed_before)):
                if report := self._problem(first):
                    return report
            if report := self._problem(stage):
                return report
        return self._report(Outcome.PASSED)

    def _retry_first(self, stage: Stage, failed_before: Collection[str]) -> Stage | None:
        """Last time's failures on their own, if that is likely to save time.

        This can only fail a patch sooner. The full run still has to pass.
        """
        before = self._baseline(stage)
        names = [
            name
            for name in failed_before
            if name in before.tests.passed and name.split("::")[0] not in self._edited
        ][:MAX_NAMED_TESTS]
        if not names or before.seconds < self._checker.plan.retry_first_after_seconds:
            return None
        return replace(stage.only(names), name=f"{stage.name} that failed last time")

    def _problem(self, stage: Stage) -> Report | None:
        """Run a stage. Returns a report only if the patch must stop here."""
        planted = self._plant(stage)
        result, seconds = self._checker._execute(stage, self._files, planted)
        self._times.append(StageTime(stage.name, seconds, result.startup_ms, result.exit_code))
        if result.exit_code == 0 and not stage.reads_tests:
            return None
        before = self._baseline(stage)
        if not before.usable(stage):
            return None  # only a retry-first run: these tests cannot run on their own
        if result.timed_out:
            return self._failed(f"{stage.name} took too long", result)
        if not stage.reads_tests:
            if before.exit_code != 0:
                self._already_failing.append(stage.name)
                return None
            return self._failed(f"{stage.name} failed", result)

        now = SuiteResult.read(result.output)
        result = replace(result, output=errors_only(result.output))
        honest = planted is not None and planted.id in now.failed
        if planted:
            now = replace(now, failed=now.failed - {planted.id})
            result = replace(result, output=planted.hide(result.output))
        broken = (now.failed - before.tests.failed) | (before.tests.passed - now.passed)
        if result.exit_code == 1 and len(broken) <= MAX_NAMED_TESTS:
            broken -= self._bad_luck(stage, broken & before.tests.passed)
        unlucky = sorted(broken & self._random)
        if broken:
            names = tuple(sorted(broken))
            reason = f"{len(names)} tests did not pass: {', '.join(names[:10])}"
            if unlucky:
                reason += f"\nThese can fail at random without the patch: {', '.join(unlucky)}"
            # Exit code 1 means the run finished, so these really are test failures.
            if result.exit_code == 1 and {n.split("::")[0] for n in names} <= set(self._edited):
                reason = f"the patch edits these tests, and the originals fail. {reason}"
                return self._report(Outcome.NEEDS_PERSON, reason, names, result.output)
            return self._failed(reason, result, names)
        explained = result.exit_code == 0 or (result.exit_code == 1 and (honest or now.failed))
        if not explained:
            return self._failed(f"{stage.name} stopped with exit code {result.exit_code}", result)
        if planted and not honest and self._fails_on_original(stage, planted):
            reason = f"the results of {stage.name} look forged: a test planted to fail did not"
            return self._report(Outcome.NEEDS_PERSON, reason, output=result.output)
        if not stage.tests:  # a few tests on their own prove nothing about the rest
            self._tamper_checked = honest
            self._already_failing.extend(sorted(now.failed & before.tests.failed))
        return None

    def _plant(self, stage: Stage) -> PlantedTest | None:
        """Choose an original test file that is known to run, and add a failing test to it."""
        if not stage.reads_tests or stage.tests:
            return None
        paths = {name.split("::")[0] for name in self._baseline(stage).tests.passed}
        usable = sorted(path for path in paths if path in self._original and path in self._files)
        return PlantedTest.create(secrets.choice(usable)) if usable else None

    def _fails_on_original(self, stage: Stage, planted: PlantedTest) -> bool:
        """Some repositories may never run a planted test. Then it proves nothing."""
        result, _ = self._checker._execute(stage, self._original, planted)
        return planted.id in SuiteResult.read(result.output).failed

    def _bad_luck(self, stage: Stage, broken: frozenset[str]) -> set[str]:
        """Tests that fail at random without the patch, and passed at least once with it."""
        flaky = self._checker._flaky(stage, self._base_sha, self._original, set(broken))
        self._random |= flaky
        unproven = set(flaky)
        for _ in range(FLAKY_TRIES):
            if not unproven:
                break
            result, _ = self._checker._execute(stage.only(unproven), self._files)
            unproven -= SuiteResult.read(result.output).passed
        self._flaky |= flaky - unproven
        return flaky - unproven

    def _baseline(self, stage: Stage) -> Baseline:
        return self._checker._baseline(stage, self._base_sha, self._original)

    def _failed(self, reason: str, result: Result, tests: tuple[str, ...] = ()) -> Report:
        return self._report(Outcome.FAILED, reason, tests, result.output)

    def _report(
        self, outcome: Outcome, reason: str = "", tests: tuple[str, ...] = (), output: str = ""
    ) -> Report:
        return Report(
            outcome,
            reason,
            commit_sha=self._commit_sha,
            failed_tests=tests,
            edited=self._edited,
            already_failing=tuple(self._already_failing),
            flaky=tuple(sorted(self._flaky)),
            tamper_checked=self._tamper_checked,
            stages=tuple(self._times),
            output=output,
        )


def _matches(path: str, patterns: tuple[str, ...]) -> bool:
    """Match at any depth, so `tests/*` also covers `package/tests/deep/file`."""
    return any(fnmatchcase(f"/{path}", f"*/{pattern}") for pattern in patterns)


def _parents(path: str) -> list[str]:
    parts = path.split("/")
    return ["/".join(parts[:end]) for end in range(1, len(parts))]


def main() -> int:
    """Check a patch by hand, without a ticket."""
    parser = argparse.ArgumentParser(prog="python -m airlock.control.checks", description=__doc__)
    parser.add_argument("patch", type=Path, help="a patch file, as written by `git diff`")
    parser.add_argument("--repo", type=Path, default=Path())
    parser.add_argument("--base", default="HEAD", help="the commit the patch was made for")
    parser.add_argument("--runtime", default=GVISOR, help="use runc only for code you trust")
    args = parser.parse_args()

    sandboxes = DockerSandboxes(f"manual-{uuid.uuid4().hex}")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        clone = Path(folder) / "repo.git"
        run("git", "clone", "-q", "--bare", str(args.repo.resolve()), str(clone))
        base_sha = run("git", "-C", str(args.repo), "rev-parse", f"{args.base}^{{commit}}")
        checker = Checker(
            ControlRepo(clone, remote=""),
            Plan(PYTHON_CHECKS.tag, PYTHON_STAGES),
            Path(folder) / "baselines",
            lambda job: run_job(sandboxes, "1-1", job, runtime=args.runtime),
        )
        started = time.monotonic()
        problem = checker.prepare(base_sha)
        print(f"original code: {problem or 'ok'} ({time.monotonic() - started:.1f} s)")
        report = checker.check(1, base_sha, args.patch.read_bytes())
    for stage in report.stages:
        print(f"{stage.name}: exit code {stage.exit_code} ({stage.seconds:.1f} s)")
    if report.edited:
        print(f"original versions used instead of: {', '.join(report.edited)}")
    if report.already_failing:
        count = len(report.already_failing)
        print(f"not verified, because they also fail without the patch: {count}")
    if report.flaky:
        print(f"fails at random, with or without the patch: {', '.join(report.flaky)}")
    if report.outcome is Outcome.PASSED and not report.tamper_checked:
        print("not checked for forged results, because a planted test did not run")
    print(f"\n{report.outcome.upper()}")
    if report.outcome is not Outcome.PASSED:
        print(report.feedback().encode("ascii", "replace").decode())
    return 0 if report.outcome is Outcome.PASSED else 1


if __name__ == "__main__":
    sys.exit(main())
