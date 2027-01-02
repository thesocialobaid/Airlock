# Judge a patch by evidence, not by its exit code alone

The Coder may say its tests pass when they don't, so Airlock runs the repository's checks itself. An exit code is not enough either: a patch that calls `os._exit(0)` ends the test run early and still returns 0.

We therefore test the original code first and record which tests pass. A patch passes only if each of those tests is seen to pass again, and no new test fails. Tests that were already failing are not blamed on the patch.

## Checking that the results are honest

The code under test runs inside pytest, so it can also change pytest, or print a fake list of passes. Before each full run Airlock adds a test with a new random name to one of the original files. It must fail. If it doesn't, yet would fail on the original code, someone interfered and a person is called. The Coder is never shown the planted test.

## Keeping the Coder away from the exam

- Existing tests are put back to their original version. New tests are allowed.
- Files that can switch checks off, such as `conftest.py` and `pyproject.toml`, always come from the original code. New ones are left out.
- Every stage runs in a fresh sandbox with no network, so nothing left behind by an earlier command can affect it.
- If only tests that the patch edited fail, a person decides. The ticket may really need that test to change.

## Tests that fail at random

When a few tests fail, Airlock runs them up to three more times on the original code. A test that both passes and fails there is random, and the result is remembered. It must then pass at least once with the patch. Any other failure counts, even if a rerun would pass, because the patch itself may have made the test unreliable.

## Staying fast without lowering the bar

- The cheapest checks run first: patch size, whether it applies, repository size, lint, then tests.
- The original code is tested once per version, before the Coder starts. A repository whose tests cannot run goes to a person before any tokens are spent.
- On a retry, if the full run takes over 10 seconds, last time's failures run first. They can only fail a patch sooner. The full run must still pass.
- Each stage is timed, so later improvements can be based on measurements.

## Alternatives considered

- **Reusing one sandbox for all tries:** saves the startup time, but the Coder could replace the test runner.
- **Running only the tests related to the change:** faster, but a patch can break something far away.
- **Rejecting every patch that edits a test:** simple, but some tickets need it.

## Consequences

- Code under test shares a process with the test runner, so a patch that recognises the planted test could still forge the results. So could one that only handles the values used in the tests. The Reviewer and the person who merges have to catch these.
- The pull request contains the Coder's versions of edited tests and settings, which were not the ones that ran. The report lists them, and the reviewer must see that list.
- Nothing is proved about tests that already fail in the sandbox, such as those that need Docker or a network. The report lists them, and the repository's own CI has to cover them.
- A test that rarely fails at random may look reliable in three tries, and can then fail a good patch.
- Each failed patch costs up to three short extra sandboxes, or six if a test turns out to be random.
- Repositories over 50 MB or 5,000 files are refused. Raising that means putting the repository in the image.
- A patch that needs a new dependency fails, because the image is built beforehand.
- The evidence is read from pytest's summary. Another test runner needs its own reader.
