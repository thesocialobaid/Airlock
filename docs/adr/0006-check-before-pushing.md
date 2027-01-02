# Check that a patch is safe before pushing it

A patch can pass every test and still do harm. A changed workflow can run on GitHub as soon as the branch is pushed, and a pushed secret has to be treated as stolen, even if it is deleted a minute later. A human reviewer sees the pull request too late for either.

So every patch is checked before it is pushed. This is also the cheapest check, so it runs before lint and tests.

## The verdicts

| Verdict | When |
| --- | --- |
| **Passed** | Nothing below was found |
| **Back to the Coder** | A secret in a known format, or an invisible character |
| **A person** | Text that only looks like a secret, pieces that form one when joined, long random-looking text, a link to another file or repository, something that cannot be read as text, or a change to a sensitive file |

Sensitive files are those that can run on GitHub or a developer's computer, change who must approve, hide changes in a review, give instructions to AI agents, or change dependencies. A ticket may really need such a change, so a script cannot decide. The full list is in `patch_check.py`.

The verdict names the file, line and rule, but never the secret.

## Nothing unchecked is ever pushed

The approval is stored for one exact commit. A commit's SHA covers its contents and its parent, so changing anything means checking again. The function that pushes refuses every other commit, whatever its tests or reviewer said. That includes draft pull requests: a failed patch may have failed because it contains a secret, so a person gets a comment on the issue instead.

## Using Gitleaks without trusting its defaults

Gitleaks knows more than 200 formats, far more than we could maintain. To add a company's own, edit `docker/secret-scan/gitleaks.toml` and rebuild the image. Testing it showed several ways past its defaults, all of which are closed:

| Way past | What Airlock does |
| --- | --- |
| A `gitleaks:allow` comment, or a settings file in the repository | Ignores both |
| Folders and file types it skips, such as `node_modules` and `.svg` | Gives it numbered files instead of real names |
| A text file that starts like a PDF | Starts every piece with an empty line |
| A secret on the edge between two parts of a big file | Cuts files into small overlapping pieces first |

It reads untrusted files, so it runs in a sandbox. Each scan includes a made-up secret that it must find. If it doesn't, the scan counts for nothing.

## Secrets in disguise

A scanner only recognises a secret that is written down as it is. Two more checks look for disguises. Both can be wrong, so they ask a person instead of failing the patch.

- **Split into pieces:** the scanner also reads every changed file with its pieces joined, both those next to each other (`"abc" + "def"`) and all quoted texts in the file, in order.
- **Encrypted, or in an unknown format:** text of 32 characters or more that is too random to be a name or a path. This also stops commit hashes and checksums, about 1 line in 20,000 of Python's standard library.

No check can recognise every disguise. These still get through:

- pieces that are in the wrong order, in different files, or changed by code
- random text shorter than 32 characters, or split into short pieces. Searching the joined pieces for random text would also stop about 1 ordinary file in 20, mostly lists of names
- a secret written as ordinary words

So the real protection is that the Coder never sees a secret. No sandbox holds Airlock's own key. Before the Coder agent is connected, files in the repository that contain secrets must be kept out of its sandbox too.

## Alternatives considered

- **Our own short list of formats:** easy to explain and has no dependencies, but would miss most services.
- **Only GitHub's push protection:** useful as a second layer, but it acts during the push and knows nothing about workflows or dependencies.
- **Reading the text of the patch:** simpler, but a patch can make Git show a text file as binary. We compare the files themselves.

## Consequences

- Some disguised secrets can still get through, as listed above.
- A few Gitleaks rules only apply to certain file names, so they never match.
- Every dependency or workflow change waits for a person, even a harmless one.
- A person cannot approve such a patch yet. That comes with escalation.
- A secret that was already in a changed file is not reported, because the patch did not add it.
