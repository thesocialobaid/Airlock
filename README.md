# Airlock

**A headless software factory that turns backlog tickets into tested, reviewed pull requests, with every AI agent confined to a disposable sandbox.**

![Status](https://img.shields.io/badge/status-design%20phase-orange)
![Sandbox](https://img.shields.io/badge/sandbox-Docker-2496ED?logo=docker&logoColor=white)
![Delivery](https://img.shields.io/badge/delivery-GitHub%20PRs-181717?logo=github&logoColor=white)

Coding agents are useful but unpredictable. They can claim tests pass when they don't, follow instructions hidden in an issue, or retry forever. Airlock treats the model as an **untrusted worker**: it can propose a patch, but ordinary deterministic code decides what runs, what it can reach, and what becomes a pull request.

> **Status:** the architecture is defined and implementation is starting. This README describes the target design; the [roadmap](#roadmap) shows what is built.

## System design

```mermaid
flowchart TB
    issue(["GitHub issue"])

    subgraph control["CONTROL PLANE · trusted · holds credentials"]
        direction LR
        queue["<b>Ticket queue</b><br/>one claim per ticket"]
        orch["<b>Orchestrator</b><br/>retry budget, cleanup"]
        publisher["<b>PR publisher</b><br/>opens the PR"]
        logs[("<b>Telemetry</b><br/>one record per run")]
        queue --> orch --> publisher --> logs
    end

    subgraph execution["EXECUTION PLANE · untrusted · disposable sandboxes"]
        direction LR
        coder["<b>Coder agent</b><br/>writes the patch"]
        checks["<b>Tests and lint</b><br/>exit code decides"]
        reviewer["<b>Reviewer agent</b><br/>clean context"]
        coder --> checks -->|"pass"| reviewer
        checks -.->|"fail"| coder
        reviewer -.->|"rejected"| coder
    end

    ready(["Pull request for human review"])
    draft(["Draft PR with failure logs"])

    issue --> control
    control ==>|"ticket + scoped token"| execution
    execution ==>|"diff + exit code + verdict"| control
    control -->|"approved"| ready
    control -->|"retries exhausted"| draft

    classDef trusted fill:#dbeafe,stroke:#2563eb,color:#0f172a
    classDef untrusted fill:#ffedd5,stroke:#ea580c,color:#0f172a
    classDef outcome fill:#dcfce7,stroke:#16a34a,color:#0f172a
    class queue,orch,publisher,logs trusted
    class coder,checks,reviewer untrusted
    class issue,ready,draft outcome
    style control fill:transparent,stroke:#2563eb
    style execution fill:transparent,stroke:#ea580c
```

Dotted arrows are retries, which the orchestrator counts and cuts off at the limit.

The boundary between the two planes is the core of the design. The side that holds credentials never executes repository code, and the side that executes repository code never holds long-lived credentials.

## How a ticket becomes a pull request

1. **Claim.** A worker locks the ticket so no other worker can pick it up.
2. **Isolate.** The orchestrator starts a fresh container with its own git worktree, resource limits and a scoped token.
3. **Code.** The Coder agent reads the issue and the repo's rules, then writes a patch.
4. **Verify.** Tests and lint run in the sandbox. The exit code decides the result, not the agent's own account of it.
5. **Review.** A separate Reviewer agent audits the raw diff against the acceptance criteria and security rules.
6. **Deliver.** The control plane opens the pull request. A human makes the merge decision.
7. **Clean up.** The container, worktree and lock are released, even if the run crashed.

A failed check or review sends the ticket back to the Coder, up to a fixed limit of 2–3 attempts. After that, Airlock opens a draft PR with the failure logs so a person can take over.

## Key design decisions

| Decision | Risk it addresses |
| --- | --- |
| **Separate control and execution planes** | Malicious code or a prompt injection in an issue reaching long-lived credentials |
| **One disposable container per ticket** | Runs interfering with each other or leaving state behind |
| **Network allowlist and CPU, memory and time limits** | Data exfiltration and runaway processes |
| **Reviewer shares no conversation with the Coder** | The Reviewer inheriting the Coder's assumptions and approving its mistakes |
| **Deterministic checks before any AI review** | Paying for, and trusting, a model where a script gives a definite answer |
| **Bounded retries with escalation** | Unlimited token spend on a ticket the agent can't solve |
| **Cleanup in `finally` blocks** | Crashed runs leaking containers or leaving tickets locked |

## Observability and evaluation

Every run will emit one structured record:

| Field | What it answers |
| --- | --- |
| `ticket_id` | Which ticket was this? |
| `sandbox_startup_ms` | How much latency does isolation add? |
| `tokens_in`, `tokens_out` | What did the run cost? |
| `retry_count` | How hard was it to get a passing patch? |
| `test_exit_code` | Did the checks actually pass? |
| `final_status` | Was it delivered or escalated? |

A replayable evaluation harness will run a fixed set of tickets against each version of the system. The headline metric is **pass@1**, the share of tickets solved on the first attempt. Held-out tests the agent never sees will help catch patches that only satisfy the visible suite.

## Tech stack

- **Agents:** Claude Agent SDK
- **Isolation:** Docker and git worktrees
- **Integration:** GitHub API and GitHub Actions
- **Evaluation:** custom replayable harness

## Roadmap

- [x] Architecture and security boundaries
- [ ] Sandbox runner: isolation, limits and guaranteed cleanup
- [ ] Ticket queue: intake, claiming and crash recovery
- [ ] Coder agent and deterministic checks
- [ ] Reviewer agent with a clean context
- [ ] PR publishing, bounded retries and escalation
- [ ] Run telemetry
- [ ] Evaluation harness and published benchmark results
