# How a ticket moves through Airlock

Each box is a state stored in the ticket database, and each arrow is a step that a worker completes. Blue is built and tested. Grey dashed boxes are not built yet, so the tests play their part.

```mermaid
flowchart TD
    intake["Ticket intake<br/>from GitHub issues"]:::todo -->|"number, title, body"| ready
    ready["READY<br/>waiting for a worker"]:::built

    ready -->|"claim: attempt + 1, lease starts"| coder["Coder writes a patch<br/>in the sandbox"]:::todo
    coder --> tests{"Tests and lint<br/>pass?"}:::todo
    tests -->|"yes: patch saved"| checks["CHECKS_PASSED"]:::built
    tests -->|"no: failed patch kept"| ready
    checks --> review{"Reviewer<br/>approves?"}:::todo
    review -->|"yes: exact commit"| approved["REVIEW_PASSED"]:::built
    review -->|"no: failed patch kept"| ready
    approved --> publish["Publish<br/>conditional push, then one PR"]:::built
    publish --> delivered(["DELIVERED"]):::done

    ready -->|"3 attempts used"| needs["NEEDS_ESCALATION"]:::built
    needs --> draft["Draft PR or issue comment"]:::todo
    draft --> escalated(["ESCALATED"]):::done

    classDef built fill:#dbeafe,stroke:#2563eb,color:#0f172a
    classDef todo fill:#f1f5f9,stroke:#64748b,color:#0f172a,stroke-dasharray:4 3
    classDef done fill:#dcfce7,stroke:#16a34a,color:#0f172a
```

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
