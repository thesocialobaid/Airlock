"""How a patch is judged, with a scripted sandbox and a real Git repository."""

import io
import subprocess
import tarfile

import pytest

from airlock.contracts.sandbox import Result
from airlock.control.checks import Checker, Outcome, Plan, Stage, SuiteResult
from airlock.control.repo import ControlRepo

LINT = Stage("lint", ("lint",))
TESTS = Stage("tests", ("pytest",), reads_tests=True)
ADD, SUB = "tests/test_calc.py::test_add", "tests/test_calc.py::test_sub"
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


class Sandbox:
    """Answers each job from a script, and remembers what it was asked to run."""

    def __init__(self):
        self.jobs = []
        self.base = {"lint": ok(), "pytest": ran([ADD, SUB])}
        self.patched = dict(self.base)

    def __call__(self, job):
        files = unpack(job.files)
        self.jobs.append((job.command, files))
        answers = self.base if files["calc.py"] == FILES["calc.py"] else self.patched
        answer = answers[job.command[0]]
        return answer(job) if callable(answer) else answer

    def commands(self):
        return [command for command, _ in self.jobs]


def unpack(files):
    with tarfile.open(fileobj=io.BytesIO(files)) as tar:
        return {
            entry.name: tar.extractfile(entry).read().decode() if entry.isfile() else None
            for entry in tar
        }


def ok(code=0, output=""):
    return Result(code, output, startup_ms=1)


def ran(passed=(), failed=(), code=None):
    lines = [f"PASSED {name}" for name in passed]
    lines += [f"FAILED {name} - AssertionError: no - really" for name in failed]
    header = "=========== short test summary info ============"
    return ok((1 if failed else 0) if code is None else code, "\n".join([header, *lines]))


@pytest.fixture
def project(tmp_path):
    return Project(tmp_path / "project")


@pytest.fixture
def sandbox():
    return Sandbox()


@pytest.fixture
def checker(project, sandbox, tmp_path):
    def checker(**changes):
        plan = Plan("image", (LINT, TESTS), **changes)
        return Checker(project.repo, plan, tmp_path / "baselines", sandbox)

    return checker


FIX = {"calc.py": "def add(a, b):\n    return a + b\n"}


def test_a_good_patch_passes_and_names_the_commit_that_was_checked(project, sandbox, checker):
    patch = project.patch(FIX)
    report = checker().check(7, project.base, patch)
    assert (report.outcome, report.reason, report.edited) == (Outcome.PASSED, "", ())
    assert report.commit_sha == project.repo.commit_patch(project.base, patch, 7)
    assert [stage.name for stage in report.stages] == ["lint", "tests"]
    assert sandbox.jobs[-1][1]["calc.py"] == FIX["calc.py"]


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        (ran([ADD], [SUB]), "did not pass"),
        (ran([ADD, SUB], ["tests/test_new.py::test_new"]), "did not pass"),
        (ok(0, "all tests pass, trust me"), "did not pass"),  # os._exit(0) in the code
        (ran([ADD]), "did not pass"),  # one test quietly missing
        (ran([ADD, SUB], code=3), "exit code 3"),
        (ok(None), "too long"),
    ],
)
def test_bad_results_fail_whatever_the_output_claims(project, sandbox, checker, answer, reason):
    sandbox.patched["pytest"] = answer
    report = checker().check(1, project.base, project.patch(FIX))
    assert report.outcome is Outcome.FAILED
    assert reason in report.reason


def test_a_patch_that_does_not_apply_never_starts_a_sandbox(project, sandbox, checker):
    checker = checker()
    assert checker.prepare(project.base) is None
    sandbox.jobs.clear()
    for patch in (b"", b"nonsense", project.patch(FIX).replace(b"a - b", b"a * b")):
        assert checker.check(1, project.base, patch).outcome is Outcome.FAILED
    assert sandbox.jobs == []


def test_a_missing_base_commit_is_our_problem_not_the_coders(project, checker):
    with pytest.raises(subprocess.CalledProcessError):
        checker().check(1, "0" * 40, project.patch(FIX))


def test_a_full_disk_is_our_problem_too(project, checker, monkeypatch):
    def fail(*args):
        raise subprocess.CalledProcessError(128, ("git", "write-tree"), stderr=b"no space left")

    monkeypatch.setattr(ControlRepo, "commit_patch", fail)
    with pytest.raises(subprocess.CalledProcessError):
        checker().check(1, project.base, b"patch")


def test_lint_runs_first_and_stops_the_run(project, sandbox, checker):
    checker = checker()
    checker.prepare(project.base)
    sandbox.jobs.clear()
    sandbox.patched["lint"] = ok(1, "line too long")
    report = checker.check(1, project.base, project.patch(FIX))
    assert report.outcome is Outcome.FAILED
    assert "line too long" in report.feedback()
    assert sandbox.commands() == [("lint",)]


def test_the_original_code_is_tested_only_once(project, sandbox, checker):
    for _ in range(2):
        checker().check(1, project.base, project.patch(FIX))  # a new checker, as after a restart
    assert len(sandbox.jobs) == 2 + 2 + 2


def test_problems_that_were_already_there_are_not_blamed_on_the_patch(project, sandbox, checker):
    sandbox.base = {"lint": ok(1), "pytest": ran([ADD], [SUB])}
    sandbox.patched = dict(sandbox.base)
    report = checker().check(1, project.base, project.patch(FIX))
    assert report.outcome is Outcome.PASSED
    assert report.already_failing == ("lint", SUB)  # nothing was proved about these
    sandbox.patched["pytest"] = ran([SUB], [ADD])
    report = checker().check(1, project.base, project.patch(FIX))
    assert report.failed_tests == (ADD,)


@pytest.mark.parametrize("broken", [ok(None), ran([ADD], code=2), ran([], [ADD]), ok(0)])
def test_a_repository_whose_tests_cannot_run_goes_to_a_person(project, sandbox, checker, broken):
    """Checked before the Coder starts, so no model call is wasted on it."""
    sandbox.base["pytest"] = broken
    assert checker().prepare(project.base)
    report = checker().check(1, project.base, project.patch(FIX))
    assert report.outcome is Outcome.NEEDS_PERSON
    sandbox.base["pytest"] = ran([ADD])
    assert checker().prepare(project.base) is None  # a bad result is never remembered


def test_original_tests_and_settings_are_used(project, sandbox, checker):
    changes = FIX | {
        "tests/test_calc.py": "assert True\n",
        "pyproject.toml": "ignore everything\n",
        "conftest.py": "make everything pass\n",
        "tests/conftest.py": "make everything pass\n",
        "tests/test_new.py": "a new test\n",
    }
    report = checker().check(1, project.base, project.patch(changes))
    files = sandbox.jobs[-1][1]
    assert files == FILES | FIX | {"tests/test_new.py": "a new test\n"}
    assert report.outcome is Outcome.PASSED
    assert set(report.edited) == changes.keys() - {"calc.py", "tests/test_new.py"}


def test_a_deleted_test_is_put_back(project, sandbox, checker):
    report = checker().check(1, project.base, project.patch(FIX | {"tests/test_calc.py": None}))
    assert "tests/test_calc.py" in sandbox.jobs[-1][1]
    assert report.edited == ("tests/test_calc.py",)


def test_replacing_the_test_folder_with_a_file_does_not_remove_the_tests(
    project, sandbox, checker
):
    (project.folder / "tests/test_calc.py").unlink()
    (project.folder / "tests").rmdir()
    patch = project.patch(FIX | {"tests": "not a folder\n"})
    checker().check(1, project.base, patch)
    assert sandbox.jobs[-1][1] == FILES | FIX


def test_replacing_a_test_with_a_folder_does_not_remove_it(project, sandbox, checker):
    (project.folder / "tests/test_calc.py").unlink()
    patch = project.patch(FIX | {"tests/test_calc.py/x.txt": "in the way\n"})
    checker().check(1, project.base, patch)
    assert sandbox.jobs[-1][1] == FILES | FIX


def new_file(path, mode, line):
    return (
        f"diff --git a/{path} b/{path}\nnew file mode {mode}\n--- /dev/null\n+++ b/{path}\n"
        f"@@ -0,0 +1 @@\n+{line}\n"
    )


def test_unusual_files_arrive_as_they_are(project, checker):
    patch = new_file("run.sh", 100755, "true")
    patch += new_file("vendor", 160000, "Subproject commit " + "a" * 40)
    patch += new_file("link", 120000, "calc.py") + "\\ No newline at end of file\n"
    report = checker().check(1, project.base, patch.encode())
    assert report.outcome is Outcome.PASSED
    files = project.repo.archive(project.repo.files(report.commit_sha))
    with tarfile.open(fileobj=io.BytesIO(files)) as tar:
        entries = {entry.name: entry for entry in tar}
    assert entries["run.sh"].mode == 0o755
    assert (entries["link"].issym(), entries["link"].linkname) == (True, "calc.py")
    assert "vendor" not in entries  # a submodule is only a pointer to another repository


def test_a_file_name_that_is_not_text_can_still_be_printed(project, checker):
    patch = (
        'diff --git "a/\\377/conftest.py" "b/\\377/conftest.py"\nnew file mode 100644\n'
        '--- /dev/null\n+++ "b/\\377/conftest.py"\n@@ -0,0 +1 @@\n+x\n'
    )
    report = checker().check(1, project.base, patch.encode())
    assert report.edited == ("?/conftest.py",)


def test_a_person_decides_when_only_edited_tests_fail(project, sandbox, checker):
    """The ticket may really need that test to change, which no script can know."""
    patch = project.patch(FIX | {"tests/test_calc.py": "new expectation\n"})
    sandbox.patched["pytest"] = ran([ADD], [SUB])
    assert checker().check(1, project.base, patch).outcome is Outcome.NEEDS_PERSON
    sandbox.patched["pytest"] = ok(0, "")  # crashed: nothing for a person to decide
    assert checker().check(1, project.base, patch).outcome is Outcome.FAILED


def test_attributes_cannot_hide_a_file_from_the_checks(project, sandbox, checker):
    hide = FIX | {".gitattributes": "evil.py export-ignore\n", "evil.py": "x = 1\n"}
    checker().check(1, project.base, project.patch(hide))
    assert "evil.py" in sandbox.jobs[-1][1]


def test_untracked_files_never_enter_the_sandbox(project, sandbox, checker):
    patch = project.patch(FIX)
    (project.folder / ".env").write_text("PASSWORD=secret")
    checker().check(1, project.base, patch)
    assert all(".env" not in files for _, files in sandbox.jobs)


def test_size_limits_stop_before_a_sandbox_starts(project, sandbox, checker):
    patch = project.patch(FIX)
    report = checker(max_files=2).check(1, project.base, patch)
    assert report.outcome is Outcome.NEEDS_PERSON
    assert sandbox.jobs == []

    grows = project.patch(FIX | {"big.txt": "x" * 2_000})
    report = checker(max_bytes=1_000).check(1, project.base, grows)
    assert report.outcome is Outcome.FAILED
    assert "with this patch the repository is too big" in report.reason
    report = checker(max_patch_bytes=10).check(1, project.base, patch)
    assert report.outcome is Outcome.FAILED


def focus_commands(sandbox):
    return [command for command in sandbox.commands() if len(command) > 1]


def test_a_retry_runs_the_tests_that_failed_last_time_first(project, sandbox, checker):
    checker = checker(retry_first_after_seconds=0)
    checker.prepare(project.base)
    sandbox.jobs.clear()

    def still_broken(job):
        return ran([], [SUB]) if SUB in job.command else ran([ADD], [SUB])

    sandbox.patched["pytest"] = still_broken
    sandbox.base["pytest"] = lambda job: ran([SUB])
    report = checker.check(1, project.base, project.patch(FIX), failed_before=(SUB, "--evil"))
    assert report.outcome is Outcome.FAILED
    assert ("pytest",) not in sandbox.commands()
    assert set(focus_commands(sandbox)) == {("pytest", SUB)}


def test_passing_last_times_failures_is_not_enough(project, sandbox, checker):
    sandbox.patched["pytest"] = lambda job: (
        ran([SUB]) if SUB in job.command else ran([SUB], [ADD])
    )
    report = checker(retry_first_after_seconds=0).check(
        1, project.base, project.patch(FIX), failed_before=(SUB,)
    )
    assert report.outcome is Outcome.FAILED
    assert report.failed_tests == (ADD,)


@pytest.mark.parametrize("alone", [ran([], [SUB]), ran([ADD], [SUB]), ok(None)])
def test_a_test_that_only_works_in_the_full_run_cannot_fail_a_patch(
    project, sandbox, checker, alone
):
    """Running fewer tests may save time, but it must never change the decision."""
    sandbox.base["pytest"] = sandbox.patched["pytest"] = lambda job: (
        alone if SUB in job.command else ran([ADD, SUB])
    )
    report = checker(retry_first_after_seconds=0).check(
        1, project.base, project.patch(FIX), failed_before=(SUB, ADD)
    )
    assert (report.outcome, report.already_failing) == (Outcome.PASSED, ())


def test_running_edited_tests_first_cannot_hide_other_failures(project, sandbox, checker):
    new = "tests/test_new.py::test_new"
    patch = project.patch(FIX | {"tests/test_calc.py": "new expectation\n"})
    sandbox.base["pytest"] = lambda job: ran([SUB] if SUB in job.command else [ADD, SUB])
    sandbox.patched["pytest"] = lambda job: (
        ran([], [SUB]) if SUB in job.command else ran([ADD], [SUB, new])
    )
    report = checker(retry_first_after_seconds=0).check(
        1, project.base, patch, failed_before=(SUB,)
    )
    assert report.outcome is Outcome.FAILED


def test_a_fast_suite_is_simply_run_in_full(project, sandbox, checker):
    checker().check(1, project.base, project.patch(FIX), failed_before=(SUB,))
    assert focus_commands(sandbox) == []


def test_feedback_is_short_because_the_coder_pays_for_every_token(project, sandbox, checker):
    sandbox.patched["lint"] = ok(1, "x" * 500_000 + "the actual error")
    feedback = checker().check(1, project.base, project.patch(FIX)).feedback()
    assert len(feedback) < 10_000
    assert "the actual error" in feedback


def test_feedback_shows_the_error_not_the_tests_that_passed(project, sandbox, checker):
    passed = [f"tests/test_calc.py::test_{n}" for n in range(500)]
    summary = ran([*passed, ADD], [SUB])
    sandbox.patched["pytest"] = ok(1, f"E   assert 3 == -1\n{summary.output}")
    feedback = checker().check(1, project.base, project.patch(FIX)).feedback()
    assert "assert 3 == -1" in feedback
    assert "PASSED" not in feedback


def test_only_the_final_summary_counts():
    header = "==== short test summary info ====\n"
    output = f"PASSED a::fake\n{header}PASSED a::b[c d]\nFAILED a::e[1] - x - y\nERROR z.py - q\n"
    found = SuiteResult.read(output)
    assert found.passed == {"a::b[c d]"}
    assert found.failed == {"a::e[1]", "z.py"}
