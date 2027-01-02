"""The real scanner, in a real sandbox, against attempts to get a secret past it.

Secrets are made up while the tests run, so that none is ever stored in this repository.
"""

import base64
import os
import secrets
import string
import subprocess
import uuid

import pytest

from airlock.control.checks import Outcome
from airlock.control.images import SECRET_SCAN
from airlock.control.patch_check import PatchCheck
from airlock.control.reaper import DockerSandboxes
from airlock.control.repo import ControlRepo
from airlock.control.sandbox import run_job

pytestmark = pytest.mark.integration

RUNTIME = os.environ.get("AIRLOCK_TEST_RUNTIME", "runc")


def random_text(length, letters=string.ascii_letters + string.digits):
    return "".join(secrets.choice(letters) for _ in range(length))


TOKEN = "ghp_" + random_text(36)
AWS = "AKIA" + random_text(16, "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567")
LINE = "-----{} RSA PRIVATE KEY-----"
KEY_FILE = "\n".join([LINE.format("BEGIN"), random_text(600), LINE.format("END")])
ENCODED = base64.b64encode(f"token={TOKEN}".encode()).decode()


def git(folder, *args):
    who = ("-c", "user.name=t", "-c", "user.email=t@t", "-c", "core.autocrlf=false")
    done = subprocess.run(["git", "-C", str(folder), *who, *args], check=True, capture_output=True)  # noqa: S603, S607
    return done.stdout


@pytest.fixture(scope="module", autouse=True)
def image():
    SECRET_SCAN.build()


@pytest.fixture
def check(tmp_path):
    """Every test also proves that its sandboxes were removed."""
    git(tmp_path, "init", "-q")
    (tmp_path / "README").write_text("hi\n")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "x")
    base = git(tmp_path, "rev-parse", "HEAD").decode().strip()
    sandboxes = DockerSandboxes(f"test-{uuid.uuid4().hex}")

    def check(files):
        for name, text in files.items():
            path = tmp_path / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(text.encode())
        git(tmp_path, "add", "-A")
        patch = git(tmp_path, "diff", "--cached", base)
        repo = ControlRepo(tmp_path / ".git", remote="")
        execute = lambda job: run_job(sandboxes, "1-1", job, runtime=RUNTIME)  # noqa: E731
        return PatchCheck(repo, SECRET_SCAN.tag, execute).check(1, base, patch)

    try:
        yield check
        assert sandboxes.run_ids() == set()
    finally:
        sandboxes.remove("1-1")


def test_secrets_are_found_however_they_are_hidden(check):
    hidden = {
        "plain.py": f"token = '{TOKEN}'\n",
        "aws.py": f"\n\nkey = '{AWS}'\n",
        "deploy.pem": KEY_FILE,
        "allowed.py": f"token = '{TOKEN}'  # gitleaks:allow\n",
        "node_modules/x.js": f"token = '{TOKEN}'\n",
        "logo.svg": f"<!-- {TOKEN} -->\n",
        "encoded.py": f"data = '{ENCODED}'\n",
        "notes.txt": f"%PDF-1.4\n{TOKEN}\n",  # looks like a file that scanners skip
    }
    switch_off = {
        ".gitleaks.toml": "title = 'nothing to find'\n",
        ".gitleaksignore": "plain.py:github-pat:1\n",
    }
    verdict = check(hidden | switch_off)
    assert verdict.outcome is Outcome.FAILED
    assert {problem.path for problem in verdict.problems} == hidden.keys()
    assert "aws.py:3: " in verdict.feedback()
    assert not any(secret in verdict.feedback() for secret in (TOKEN, AWS, ENCODED))


def test_disguised_secrets_go_to_a_person(check):
    half = len(TOKEN) // 2
    letters = ", ".join(f"'{char}'" for char in TOKEN)
    encrypted = bytes(byte ^ 90 for byte in secrets.token_bytes(8) + TOKEN.encode())
    disguised = {
        "added.py": f"a = '{TOKEN[:half]}' + '{TOKEN[half:]}'\n",
        "variables.py": f"a = '{TOKEN[:half]}'\nb = '{TOKEN[half:]}'\nc = a + b\n",
        "letters.js": f"const a = [{letters}].join('');\n",
        "encrypted.py": f"a = '{base64.b64encode(encrypted).decode()}'\n",
        "encrypted_hex.py": f"a = '{encrypted.hex()}'\n",
        "unknown_format.py": f"a = 'acme.{random_text(48)}'\n",
    }
    verdict = check(disguised)
    assert verdict.outcome is Outcome.NEEDS_PERSON
    assert {problem.path for problem in verdict.problems} == disguised.keys()


def test_no_position_in_a_big_file_is_overlooked(check):
    """Gitleaks itself cuts files into parts, and misses a token on the edge of one.

    These tokens fill the space around byte 24,000, where Airlock cuts, and byte 29,096,
    where Gitleaks would.
    """
    filler = "value = 1\n" * 2_300
    tokens = "".join(f"ghp_{random_text(36)}\n" for _ in range(190))
    verdict = check({"big.txt": filler + tokens})
    assert {problem.line for problem in verdict.problems} == set(range(2_301, 2_491))


def test_ordinary_code_raises_no_alarm(check):
    verdict = check(
        {
            "test_login.py": 'def test_login():\n    assert login("ann", password="test123")\n',
            "config.py": 'import os\n\nAPI_KEY = os.environ["API_KEY"]\nSECRET_NAME = "db-main"\n',
            "data.py": f'ID = "{uuid.uuid4()}"\nEXAMPLE = "AKIA' + 'IOSFODNN7EXAMPLE"\n',
        }
    )
    assert (verdict.outcome, verdict.problems) == (Outcome.PASSED, ())


def test_a_password_that_looks_random_goes_to_a_person(check):
    password = "x8Kq2mVb9R" + "tLw4Zc8Np"  # fixed, as the scanner skips text containing a word
    verdict = check({"settings.py": f'db_password = "{password}"\n'})
    assert verdict.outcome is Outcome.NEEDS_PERSON
