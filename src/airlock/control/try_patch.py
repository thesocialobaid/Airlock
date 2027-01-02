"""Judges a patch by hand, without a ticket: is it safe to push, and does it work?"""

import argparse
import sys
import tempfile
import time
import uuid
from pathlib import Path

from airlock.contracts.sandbox import Job, Result
from airlock.control._process import run
from airlock.control.checks import PYTHON_STAGES, Checker, Outcome, Plan
from airlock.control.images import PYTHON_CHECKS, SECRET_SCAN
from airlock.control.patch_check import PatchCheck
from airlock.control.reaper import DockerSandboxes
from airlock.control.repo import ControlRepo
from airlock.control.sandbox import GVISOR, run_job


def main() -> int:
    command = "python -m airlock.control.try_patch"
    parser = argparse.ArgumentParser(prog=command, description=__doc__)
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
        repo = ControlRepo(clone, remote="")
        patch = args.patch.read_bytes()

        def execute(job: Job) -> Result:
            return run_job(sandboxes, "1-1", job, runtime=args.runtime)

        verdict = PatchCheck(repo, SECRET_SCAN.tag, execute).check(1, base_sha, patch)
        print(f"safe to push: {verdict.outcome.upper()}")
        if verdict.outcome is not Outcome.PASSED:
            print(verdict.feedback())
            return 1

        plan = Plan(PYTHON_CHECKS.tag, PYTHON_STAGES)
        checker = Checker(repo, plan, Path(folder) / "baselines", execute)
        started = time.monotonic()
        problem = checker.prepare(base_sha)
        state = "cannot be checked" if problem else "ok"
        print(f"original code: {state} ({time.monotonic() - started:.1f} s)")
        report = checker.check(1, base_sha, patch)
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
    print(f"\nworks: {report.outcome.upper()}")
    if report.outcome is not Outcome.PASSED:
        print(report.feedback().encode("ascii", "replace").decode())
    return 0 if report.outcome is Outcome.PASSED else 1


if __name__ == "__main__":
    sys.exit(main())
