# How a ticket moves through Airlock

Each box is a state stored in the ticket database, and each arrow is a step that a worker completes. Blue is built and tested. Grey dashed boxes are not built yet, so the tests play their part.

```mermaid
flowchart TD
    issue(["GitHub issue"]) --> trusted{"Approved by a maintainer,<br/>unchanged since?"}:::built
    trusted -->|"no"| person["Held for a person"]:::built
    trusted -->|"yes"| checker{"Text looks safe?"}:::built
    checker -->|"no"| person
    checker -->|"yes, or override added"| ready
    ready["READY<br/>waiting for a worker"]:::built

    ready -->|"claim: attempt + 1, lease starts"| coder["Coder writes a patch<br/>in the sandbox"]:::todo
    coder --> safe{"Safe to push?"}:::built
    safe -->|"yes: commit marked safe"| tests{"Tests and lint<br/>pass?"}:::built
    safe -->|"no: never pushed"| ready
    tests -->|"yes: patch saved"| checks["CHECKS_PASSED"]:::built
    tests -->|"no: failed patch kept"| ready
    checks --> review{"Reviewer<br/>approves?"}:::todo
    review -->|"yes: exact commit"| approved["REVIEW_PASSED"]:::built
    review -->|"no: failed patch kept"| ready
    approved --> publish["Publish<br/>only a commit marked safe,<br/>conditional push, then one PR"]:::built
    publish --> delivered(["DELIVERED"]):::done

    ready -->|"3 attempts used"| needs["NEEDS_ESCALATION"]:::built
    needs --> draft["Draft PR, or an issue comment<br/>if the patch is not safe to push"]:::todo
    draft --> escalated(["ESCALATED"]):::done

    classDef built fill:#dbeafe,stroke:#2563eb,color:#0f172a
    classDef todo fill:#f1f5f9,stroke:#64748b,color:#0f172a,stroke-dasharray:4 3
    classDef done fill:#dcfce7,stroke:#16a34a,color:#0f172a
```

## Approving an issue

1. Read the issue, then add the `airlock-approved` label. It counts only if you have write access.
2. If the issue is edited afterwards, the approval no longer counts. Read it again, then remove and re-add the label.
3. If the checker raises a false alarm, add `airlock-override` as well.

The Coder receives the text as GitHub displays it, so HTML comments and invisible characters are left out. Formatting such as code fences is lost too.

Check a repository with `python -m airlock.control.intake owner/name`. It reads GitHub through the `gh` command and prints which issues were queued or held.

## Is it safe to push?

Before anything else, the patch is searched for secrets, invisible characters, and changes to sensitive files such as GitHub workflows. It is read, never run. The approval is stored for that exact commit, and only approved commits can be pushed. The [decision record](adr/0006-check-before-pushing.md) lists the rules.

## Does it work?

```mermaid
flowchart TD
    original["Test the original code<br/>once per version"] -->|"its tests cannot run,<br/>or it is too big"| person(["A person"])
    original --> applies{"Applies, and<br/>not too big?"}
    applies -->|"no"| coder(["Back to the Coder"])
    applies -->|"yes"| restore["Put back original<br/>tests and settings"]
    restore --> lint{"Lint passes?"}
    lint -->|"no"| coder
    lint -->|"yes"| retry{"Last time's failures<br/>pass now?"}
    retry -->|"no"| coder
    retry -->|"yes, or first try"| full{"Every test that<br/>passed before<br/>passes again?"}
    full -->|"yes"| honest{"Did the planted<br/>test fail?"}
    honest -->|"yes"| review(["Reviewer"])
    honest -->|"no: forged results"| person
    full -->|"no"| coder
    full -->|"only tests it edited fail"| person
```

Try it on any Python repository whose tests need only pytest and Git. `runc` is for development machines without gVisor, and only for code you trust:

```bash
python -m airlock.control.images
python -m airlock.control.try_patch my.patch --repo path/to/repo --runtime runc
```

The [decision record](adr/0005-evidence-not-exit-codes.md) explains the rules.

## When a worker crashes

The ticket keeps its last saved state. Once the lease lapses, another worker claims it and continues from that state in a new sandbox. A crash uses up an attempt, and after three attempts any unfinished ticket moves to `NEEDS_ESCALATION`, whichever state it was in.

```mermaid
sequenceDiagram
    participant A as Worker A
    participant DB as Ticket database
    participant B as Worker B
    participant G as GitHub
    A->>DB: claim ticket (attempt 1)
    Note over A: laptop sleeps, lease lapses
    B->>DB: claim ticket (attempt 2)
    B->>G: push, only if the branch has not moved
    B->>DB: check lease: still attempt 2
    B->>G: open the PR
    B->>DB: DELIVERED
    Note over A: wakes up
    A->>G: late push
    G-->>A: rejected, the branch has moved
    A->>DB: check lease
    DB-->>A: lease lost, stop
```

[test_workflow.py](../tests/unit/test_workflow.py) runs four mock tickets through this process. The [decision record](adr/0001-leases-and-conditional-writes.md) explains why it works this way.
