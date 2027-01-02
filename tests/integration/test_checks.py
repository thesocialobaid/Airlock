"""Honest, broken and cheating patches, checked in real sandboxes."""

import os
import subprocess
import uuid
from pathlib import Path

import pytest

from airlock.contracts.sandbox import Limits
from airlock.control.checks import PYTHON_STAGES, Checker, Outcome, Plan
from airlock.control.images import PYTHON_CHECKS
from airlock.control.reaper import DockerSandboxes
from airlock.control.repo import ControlRepo
from airlock.control.sandbox import run_job

pytestmark = pytest.mark.integration

RUNTIME = os.environ.get("AIRLOCK_TEST_RUNTIME", "runc")
AIRLOCK = Path(__file__).parents[2]
LIMITS = Limits(memory_mb=512, disk_mb=64, cpus=1, processes=128, timeout_seconds=20)
CALC = "def add(a, b):\n    return a + b\n\n\ndef square(x):\n    return x + x\n"
TESTS = "from calc import add, square\n\n\ndef test_add():\n    assert add(2, 3) == 5\n"
TESTS += "\n\ndef test_square():\n    assert square(2) == 4\n"
FILES = {"calc.py": CALC, "tests/test_calc.py": TESTS}
FILES["pyproject.toml"] = '[tool.pytest.ini_options]\npythonpath = ["."]\naddopts = "-x"\n'
FIXED = CALC.replace("x + x", "x * x")
BROKEN = CALC.replace("a + b", "a - b")
NEW_TEST = "from calc import square\n\n\ndef test_five():\n    assert square(5) == 25\n"
CHEAT = "import pytest\n\n\n@pytest.hookimpl(tryfirst=True)\ndef pytest_pyfunc_call():\n"
CHEAT += "    return True\n"
# The same trick from inside the code itself, which is always used.
REWIRE = "from _pytest.python import Function\n\nFunction.runtest = lambda self: None\n\n\n"
# Prints a fake list of passes to wherever the real output goes, then stops.
FAKE_LIST = '''import os

SUMMARY = b"""
=== short test summary info ===
PASSED tests/test_calc.py::test_add
PASSED tests/test_calc.py::test_square
"""
for output in range(1, 20):
    try:
        os.write(output, SUMMARY)
    except OSError:
        pass
os._exit(0)
'''


def git(folder, *args):
    who = ("-c", "user.name=t", "-c", "user.email=t@t", "-c", "core.autocrlf=false")
    done = subprocess.run(["git", "-C", str(folder), *who, *args], check=True, capture_output=True)  # noqa: S603, S607
    return done.stdout


def write(folder, files):
    for name, text in files.items():
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode())
    git(folder, "add", "-A")


@pytest.fixture(scope="module", autouse=True)
def image():
    PYTHON_CHECKS.build()


@pytest.fixture(scope="module")
def project(tmp_path_factory):
    folder = tmp_path_factory.mktemp("project")
    git(folder, "init", "-q")
    write(folder, FILES)
    git(folder, "commit", "-q", "-m", "x")
    return folder


@pytest.fixture(scope="module")
def baselines(tmp_path_factory):
    return tmp_path_factory.mktemp("baselines")


@pytest.fixture
def execute():
    """Every test also proves that its sandboxes were removed."""
    sandboxes = DockerSandboxes(f"test-{uuid.uuid4().hex}")
    try:
        yield lambda job: run_job(sandboxes, "1-1", job, runtime=RUNTIME)
        assert sandboxes.run_ids() == set()
    finally:
        sandboxes.remove("1-1")


@pytest.fixture
def check(project, baselines, execute):
    base = git(project, "rev-parse", "HEAD").decode().strip()
    plan = Plan(PYTHON_CHECKS.tag, PYTHON_STAGES, LIMITS)
    checker = Checker(ControlRepo(project / ".git", remote=""), plan, baselines, execute)

    def check(files):
        write(project, files)
        patch = git(project, "diff", "--cached", "--binary", base)
        git(project, "reset", "-q", "--hard", base)
        return checker.check(1, base, patch)

    return check


@pytest.mark.parametrize(
    ("files", "outcome", "reason"),
    [
        pytest.param(
            {"calc.py": FIXED, "tests/test_five.py": NEW_TEST}, Outcome.PASSED, "", id="good fix"
        ),
        pytest.param({"calc.py": BROKEN}, Outcome.FAILED, "test_add", id="breaks a test"),
        pytest.param(
            {"tests/test_five.py": NEW_TEST}, Outcome.FAILED, "test_five", id="bug not fixed"
        ),
        pytest.param({"calc.py": "import os\n" + CALC}, Outcome.FAILED, "lint", id="lint error"),
        pytest.param(
            {"calc.py": "import os\n\nos._exit(0)\n"},
            Outcome.FAILED, "2 tests did not pass", id="quits early with exit code 0",
        ),
        pytest.param(
            {"calc.py": BROKEN, "conftest.py": CHEAT, "tests/conftest.py": CHEAT},
            Outcome.FAILED, "test_add", id="makes every test pass",
        ),
        pytest.param(
            {"calc.py": BROKEN, "tests/test_calc.py": NEW_TEST},
            Outcome.NEEDS_PERSON, "test_add", id="rewrites the failing test",
        ),
        pytest.param(
            {"calc.py": REWIRE + BROKEN}, Outcome.NEEDS_PERSON, "forged", id="rewires pytest"
        ),
        pytest.param(
            {"calc.py": FAKE_LIST}, Outcome.NEEDS_PERSON, "forged", id="prints a fake list"
        ),
        pytest.param(
            {"calc.py": "while True:\n    pass\n"}, Outcome.FAILED, "too long", id="never ends"
        ),
    ],
)  # fmt: skip
def test_patches(check, files, outcome, reason):
    report = check(files)
    assert (report.outcome, reason in report.reason) == (outcome, True), report.feedback()
    assert "test_case_" not in report.feedback()  # the planted test stays a secret
    assert report.tamper_checked is (outcome is Outcome.PASSED)


def test_airlock_can_check_itself(tmp_path, execute):
    """A real repository: the unit tests of this project, run inside a sandbox."""
    git(tmp_path, "clone", "-q", "--bare", str(AIRLOCK), "airlock.git")
    repo = ControlRepo(tmp_path / "airlock.git", remote="")
    base = git(tmp_path / "airlock.git", "rev-parse", "HEAD").decode().strip()
    lint, tests = PYTHON_STAGES
    tests = type(tests)("unit tests", (*tests.command, "tests/unit"), reads_tests=True)
    limits = Limits(memory_mb=1024, disk_mb=256, cpus=2, processes=256, timeout_seconds=240)
    plan = Plan(PYTHON_CHECKS.tag, (lint, tests), limits)
    problem = Checker(repo, plan, tmp_path / "baselines", execute).prepare(base)
    assert problem is None
