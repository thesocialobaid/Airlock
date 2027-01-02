"""What may be pushed, with a scripted scanner and a real Git repository."""

import io
import json
import subprocess
import tarfile

import pytest
from sample_project import FILES, Project, new_file

from airlock.contracts.sandbox import Result
from airlock.control import patch_check
from airlock.control.checks import Outcome
from airlock.control.patch_check import PatchCheck, ScannerBroken
from airlock.control.repo import ControlRepo

FIX = {"calc.py": "def add(a, b):\n    return a + b\n"}


class Scanner:
    """Reports the planted secret, and every word that starts with KEY or GUESS.

    A word that starts with ENC stands for an encoded secret, which is reported decoded.
    """

    def __init__(self):
        self.jobs = []
        self.blind = False
        self.result = None

    def __call__(self, job):
        self.jobs.append(job)
        found = []
        with tarfile.open(fileobj=io.BytesIO(job.files)) as tar:
            for entry in tar:
                lines = tar.extractfile(entry).read().decode(errors="replace").split("\n")
                for number, line in enumerate(lines, start=1):
                    for word in line.replace("'", " ").split():
                        found += self.judge(entry.name, number, word)
        return self.result or Result(0, json.dumps(found), startup_ms=1)

    def judge(self, name, number, word):
        rules = {
            "KEY": "github-pat",
            "ghp_": "github-pat",
            "GUESS": "generic-api-key",
            "ENC": "jwt-base64",
        }
        for start, rule in rules.items():
            if word.startswith(start) and not (self.blind and start == "ghp_"):
                secret = word.replace("ENC", "decoded")
                yield {"RuleID": rule, "File": name, "StartLine": number, "Secret": secret}


@pytest.fixture
def project(tmp_path):
    return Project(tmp_path / "project")


@pytest.fixture
def scanner():
    return Scanner()


@pytest.fixture
def check(project, scanner):
    def check(patch):
        if isinstance(patch, dict):
            patch = project.patch(patch)
        elif isinstance(patch, str):
            patch = patch.encode()
        return PatchCheck(project.repo, "image", scanner).check(7, project.base, patch)

    return check


def found(verdict):
    return [str(problem) for problem in verdict.problems]


def test_a_normal_patch_is_safe_and_the_verdict_names_its_commit(project, check):
    patch = project.patch(FIX | {"tests/test_new.py": "def test_new():\n    assert True\n"})
    verdict = check(patch)
    assert (verdict.outcome, verdict.problems) == (Outcome.PASSED, ())
    assert verdict.commit_sha == project.repo.commit_patch(project.base, patch, 7)


def test_a_secret_goes_back_to_the_coder_without_being_repeated(check):
    verdict = check({"config.py": "a = 1\nb = KEY123\n"})
    assert verdict.outcome is Outcome.FAILED
    assert found(verdict) == ["config.py:2: contains a secret (github-pat)"]
    assert "KEY123" not in repr(verdict) + verdict.feedback()


def test_a_guess_goes_to_a_person(check):
    verdict = check({"config.py": "b = GUESS123\n"})
    assert verdict.outcome is Outcome.NEEDS_PERSON
    assert found(verdict) == ["config.py:1: may contain a secret (generic-api-key)"]


def test_a_secret_that_was_already_there_is_not_blamed_on_the_patch(project, scanner):
    project.write({"config.py": "a = KEY1\n"})
    project.base = project.commit()
    checker = PatchCheck(project.repo, "image", scanner)
    edit = project.patch({"config.py": "# moved down\na = KEY1\n"})
    assert checker.check(1, project.base, edit).outcome is Outcome.PASSED
    rename = project.patch({"config.py": None, "settings.py": "a = KEY1\n"})
    assert checker.check(1, project.base, rename).outcome is Outcome.PASSED
    twice = project.patch({"config.py": "a = KEY1\nb = KEY1\n"})
    assert checker.check(1, project.base, twice).outcome is Outcome.PASSED
    another = project.patch({"config.py": "a = KEY1\nb = KEY2\n"})
    assert checker.check(1, project.base, another).outcome is Outcome.FAILED


def test_big_files_are_scanned_in_overlapping_pieces(check, scanner):
    lines = [f"line {n}" for n in range(1, 9001)]
    lines[2999] = lines[7999] = "KEY1"
    verdict = check({"big.txt": "\n".join(lines)})
    assert found(verdict) == [f"big.txt:{n}: contains a secret (github-pat)" for n in (3000, 8000)]
    with tarfile.open(fileobj=io.BytesIO(scanner.jobs[0].files)) as tar:
        pieces = [tar.extractfile(entry).read() for entry in tar if entry.name != "planted"]
    assert len(pieces) > 3
    assert all(piece.startswith(b"\n") and len(piece) <= 24_001 for piece in pieces)


def test_a_secret_on_the_edge_of_a_piece_is_found(check):
    assert check({"big.txt": "x" * 23_998 + " KEY1\n"}).outcome is Outcome.FAILED


def test_an_old_encoded_secret_is_not_taken_for_a_new_one(project, scanner):
    project.write({"old.txt": "ENC1\n"})
    project.base = project.commit()
    patch = project.patch({"old.txt": "ENC1\nmore\n"})
    verdict = PatchCheck(project.repo, "image", scanner).check(1, project.base, patch)
    assert verdict.outcome is Outcome.PASSED
    patch = project.patch({"old.txt": "ENC1\nENC2\n"})
    verdict = PatchCheck(project.repo, "image", scanner).check(1, project.base, patch)
    assert found(verdict) == ["old.txt:2: contains a secret (jwt-base64)"]


@pytest.mark.parametrize(
    "code",
    [
        "a = 1\nb = 'KE' + 'Y1'\n",
        "a = 1\nb = ['KE', 'Y1']\n",
        "a = 1\nb = ('K'\n  'E'\n  'Y1')\n",
        "a = 1\nb = 'KE'\nc = 'Y1'\nd = b + c\n",
        'a = 1\nb = "KE" + `Y1`\n',
        "a = 'x' + 'y'\nb = 'KE' + 'Y1'\n",  # only found by joining neighbours
    ],
)
def test_a_secret_split_into_pieces_goes_to_a_person(check, code):
    verdict = check({"config.py": code})
    assert verdict.outcome is Outcome.NEEDS_PERSON
    assert found(verdict) == [
        "config.py:2: has pieces that together look like a secret (github-pat)"
    ]


def test_pieces_that_were_already_there_or_only_look_suspicious_are_ignored(project, scanner):
    project.write({"old.py": "b = 'KE' + 'Y1'\n"})
    project.base = project.commit()
    patch = project.patch({"old.py": "b = 'KE' + 'Y1'\nc = 'GUE' + 'SS1'\n"})
    verdict = PatchCheck(project.repo, "image", scanner).check(1, project.base, patch)
    assert verdict.problems == ()


def test_a_whole_secret_is_not_also_reported_as_split(check):
    verdict = check({"config.py": "b = 'KEY1'\nc = 'a' + 'b'\n"})
    assert found(verdict) == ["config.py:1: contains a secret (github-pat)"]


RANDOM = "q7Zt2LxV9" + "bKc4WmR8sYhD3nGf6JpT1vQe5Xa0UoB"  # split, so that we do not flag this


def test_the_line_is_right_when_earlier_lines_were_joined_too(check):
    verdict = check({"config.py": "a = ('x'\n  'y')\nb = '' + 'KE' + 'Y1'\n"})
    assert [problem.line for problem in verdict.problems] == [3]


@pytest.mark.parametrize("text", [RANDOM, "9f8b7c6d5e4f3a2b" * 2])
def test_random_text_goes_to_a_person_unless_it_was_already_there(project, scanner, text):
    check = PatchCheck(project.repo, "image", scanner).check
    verdict = check(1, project.base, project.patch({"data.py": f"a = 1\nb = '{text}'\n"}))
    assert verdict.outcome is Outcome.NEEDS_PERSON
    assert found(verdict) == [
        "data.py:2: contains random-looking text, which may be a secret in disguise"
    ]
    assert text not in repr(verdict)

    project.write({"data.py": f"b = '{text}'\n"})
    project.base = project.commit()
    moved = project.patch({"data.py": f"settings = ['{text}']\n"})
    assert check(1, project.base, moved).outcome is Outcome.PASSED


def test_random_text_is_reported_once_per_file(check):
    lines = "".join(f"{digit}{'9f8b7c6d5e4f3a2b' * 2}\n" for digit in range(3))
    assert found(check({"sums.txt": "sums\n" + lines})) == [
        "sums.txt:2: contains random-looking text, which may be a secret in disguise (on 3 lines)"
    ]


@pytest.mark.parametrize(
    "line",
    [
        "src/airlock/control/a_rather_long_folder_name/patch_check.py",
        "test_a_very_long_name_for_a_test_that_explains_itself_in_2_ways",
        "AbstractSingletonProxyFactoryBean2Configuration",
        "=" * 80,
        "0" * 64,
        "commit 9f8b7c6d5e4f3a2b7c6d",
        "the-quick-brown-fox-jumps-over-the-lazy-dog-1984",
        "https://example.com/docs/getting-started/installation-guide-2",
    ],
)
def test_long_ordinary_text_raises_no_alarm(check, line):
    assert check({"notes.txt": line + "\n"}).outcome is Outcome.PASSED


def test_one_line_is_reported_once(check):
    assert len(check({"a.txt": "KEY1 KEY2\n"}).problems) == 1


def test_an_old_secret_cut_in_half_is_not_taken_for_a_new_one(project, scanner):
    old = "x" * 23_990 + " KEY" + "1" * 30
    project.write({"old.txt": old + "\n"})
    project.base = project.commit()
    patch = project.patch({"old.txt": "xxx" + old + "\n"})
    verdict = PatchCheck(project.repo, "image", scanner).check(1, project.base, patch)
    assert verdict.outcome is Outcome.PASSED


def test_file_names_cannot_influence_the_scanner(scanner, check):
    check({"node_modules/x.js": "KEY1\n", ".gitleaksignore": "x\n", ".gitleaks.toml": "x\n"})
    with tarfile.open(fileobj=io.BytesIO(scanner.jobs[0].files)) as tar:
        names = set(tar.getnames())
    assert names == {"new/0-1-0", "new/1-1-1", "new/2-1-2", "planted"}


def test_a_scanner_that_misses_the_planted_secret_is_not_believed(scanner, check):
    scanner.blind = True
    with pytest.raises(ScannerBroken):
        check(FIX)


def test_a_broken_report_never_shows_up_in_an_error(scanner, check):
    scanner.result = Result(1, "KEY123 crashed", startup_ms=1)
    with pytest.raises(ScannerBroken) as error:
        check(FIX)
    assert "KEY123" not in str(error.value)
    assert error.value.__suppress_context__


def test_overloading_the_scanner_does_not_pass(scanner, check):
    scanner.result = Result(None, "", startup_ms=1)
    assert check(FIX).outcome is Outcome.NEEDS_PERSON
    scanner.result = Result(0, "x" * 1_000_000, startup_ms=1)
    assert check(FIX).outcome is Outcome.FAILED
    scanner.result = None
    verdict = check({"a.txt": "".join(f"KEY{n}\n" for n in range(201))})
    assert found(verdict) == ["the patch: contains too many possible secrets to list"]


@pytest.mark.parametrize(
    "path",
    [
        ".github/workflows/ci.yml", ".github/actions/x/action.yml", ".github/dependabot.yml",
        "docs/CODEOWNERS", ".gitlab-ci.yml", ".gitattributes", "sub/.gitattributes",
        ".gitmodules", ".vscode/tasks.json", ".pre-commit-config.yaml", "CLAUDE.md",
        "sub/AGENTS.md", ".claude/settings.json", "requirements-dev.txt", "app/pyproject.toml",
        "web/package.json", "uv.lock", "docker/x/Dockerfile", "Dockerfile.prod",
    ],
)  # fmt: skip
def test_sensitive_files_go_to_a_person(check, path):
    verdict = check(new_file(path, 100644, "x"))
    assert verdict.outcome is Outcome.NEEDS_PERSON
    assert found(verdict)[0].startswith(path)


@pytest.mark.parametrize(
    "path",
    ["src/github/workflows.py", "docs/requirements.md", "src/lock.py", "claude.py", "blocks.txt"],
)
def test_similar_names_raise_no_alarm(check, path):
    assert check(new_file(path, 100644, "x")).outcome is Outcome.PASSED


def test_deleting_a_sensitive_file_goes_to_a_person(check):
    assert check({"pyproject.toml": None}).outcome is Outcome.NEEDS_PERSON


def test_links_out_of_the_repository_go_to_a_person(check, scanner):
    link = new_file("link", 120000, "/etc/passwd") + "\\ No newline at end of file\n"
    assert check(link).outcome is Outcome.NEEDS_PERSON
    submodule = new_file("vendor", 160000, "Subproject commit " + "a" * 40)
    verdict = check(submodule)
    assert found(verdict) == ["vendor: points to another file or repository"]
    assert len(scanner.jobs) == 1  # a submodule has nothing to scan


def test_making_a_file_executable_is_fine(check):
    assert check(new_file("run.sh", 100755, "true")).outcome is Outcome.PASSED


@pytest.mark.parametrize("char", ["\u202e", "\u200b", "\u2066", "\U000e0041", "\u3164", "\x1b"])
def test_invisible_characters_go_back_to_the_coder(check, char):
    verdict = check({"calc.py": f"def add(a, b):\n    return a{char} + b\n"})
    assert verdict.outcome is Outcome.FAILED
    assert found(verdict) == ["calc.py:2: contains an invisible character"]


def test_ordinary_text_in_any_language_raises_no_alarm(check):
    text = "\ufeffname = 'Zoë محمد 山田'\r\n\tok = '⚠️ ✅'\n\f\n"
    assert check({"names.py": text}).outcome is Outcome.PASSED


def test_invisible_characters_that_were_already_there_are_ignored(project, scanner):
    project.write({"old.py": "a = '\u200b'\nb = 1\n"})
    project.base = project.commit()
    patch = project.patch({"old.py": "a = '\u200b'\nb = 2\n"})
    verdict = PatchCheck(project.repo, "image", scanner).check(1, project.base, patch)
    assert verdict.outcome is Outcome.PASSED


def test_unreadable_files_go_to_a_person(project, scanner, check):
    (project.folder / "data.txt").write_bytes(b"caf\xe9\n")
    patch = project.patch({})
    assert found(check(patch)) == ["data.txt: is not readable text"]

    (project.folder / "data.txt").write_bytes(b"caf\xe9\n")
    project.base = project.commit()
    (project.folder / "data.txt").write_bytes(b"caf\xe9s\n")
    assert check(project.patch({})).outcome is Outcome.PASSED  # it never was readable


@pytest.mark.parametrize(
    ("patch", "outcome"),
    [
        ("diff --git a/x b/x\nnew file mode 100644\nindex 0..1\nGIT binary patch\n", "person"),
        ("diff --git a/calc.py b/y\ncopy from calc.py\ncopy to y\n", "coder"),
        ("x" * 1_000_001, "coder"),
        ("nonsense", "coder"),
        ("", "coder"),
    ],
)
def test_patches_that_could_grow_are_refused_before_git_reads_them(
    check, scanner, monkeypatch, patch, outcome
):
    if patch and patch != "nonsense":
        monkeypatch.setattr(ControlRepo, "commit_patch", None)
    verdict = check(patch)
    expected = {"person": Outcome.NEEDS_PERSON, "coder": Outcome.FAILED}[outcome]
    assert (verdict.outcome, verdict.commit_sha) == (expected, None)
    assert scanner.jobs == []


def test_files_too_big_to_scan_go_to_a_person(check, scanner, monkeypatch):
    monkeypatch.setattr(patch_check, "MAX_SCAN_BYTES", 10)
    assert check(FIX).outcome is Outcome.NEEDS_PERSON
    assert scanner.jobs == []


def test_what_the_coder_can_fix_comes_before_asking_a_person(check):
    verdict = check(new_file(".github/workflows/ci.yml", 100644, "KEY1"))
    assert verdict.outcome is Outcome.FAILED
    assert len(verdict.problems) == 2
    assert "secret" in found(verdict)[0]


def test_feedback_is_short_and_printable(check):
    many = "".join(f"KEY{n}\n" for n in range(150))
    feedback = check({"a.txt": many}).feedback()
    assert len(feedback.splitlines()) == 51
    assert feedback.endswith("and 100 more")
    odd = new_file('"b/\\033[2Jx/CLAUDE.md"', 100644, "x").replace("a/\"b/", "\"a/")
    odd = odd.replace('b/"b/', '"b/')
    assert "\x1b" not in check(odd).feedback()


def test_a_missing_base_commit_is_our_problem(project, scanner):
    with pytest.raises(subprocess.CalledProcessError):
        PatchCheck(project.repo, "image", scanner).check(1, "0" * 40, project.patch(FIX))


def test_the_sample_project_itself_raises_no_alarm_when_edited(check):
    assert check({"calc.py": FILES["calc.py"] + "\n"}).outcome is Outcome.PASSED
