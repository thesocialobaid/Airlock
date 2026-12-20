# Airlock

**A headless software factory that turns backlog tickets into tested, reviewed pull requests, using AI agents confined to disposable sandboxes.**

![Status](https://img.shields.io/badge/status-design%20phase-orange)
![Sandbox](https://img.shields.io/badge/sandbox-Docker-2496ED?logo=docker&logoColor=white)
![Delivery](https://img.shields.io/badge/delivery-GitHub%20PRs-181717?logo=github&logoColor=white)

[System design](#system-design) · [Workflow](#workflow) · [Security model](#security-model) · [Design decisions](#design-decisions) · [Evaluation](#observability-and-evaluation) · [Roadmap](#roadmap)

Coding agents are capable but unpredictable. They can report passing tests that never passed, follow instructions hidden in an issue, or retry without end. Airlock treats the model as an **untrusted worker**. Agents write and review patches, while deterministic code controls what runs, what each agent can reach, and when it has to stop.

> **Status:** the architecture is defined and implementation is starting. This README describes the target design, and the [roadmap](#roadmap) tracks what has been built.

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

The boundary between the two planes is the core of the design. The control plane holds credentials and never executes repository code. The execution plane runs repository code and never holds long-lived credentials.

Dotted arrows are retries. The orchestrator counts them and stops the run at the limit.

## Workflow

1. **Claim.** A worker locks the ticket so no other worker can pick it up.
2. **Isolate.** The orchestrator starts a fresh container with its own git worktree, resource limits and scoped token.
3. **Code.** The Coder agent reads the issue and the repo's rules, then writes a patch.
4. **Verify.** Tests and lint run in the sandbox. The exit code decides the result, not the agent's account of it.
5. **Review.** A separate Reviewer agent audits the raw diff against the acceptance criteria and security rules.
6. **Deliver.** The control plane opens the pull request. A human makes the merge decision.
7. **Clean up.** The container, worktree and lock are released, even if the run crashed.

A failed check or review sends the ticket back to the Coder, with a fixed budget of 2–3 retries. Once that is spent, Airlock opens a draft PR with the failure logs so a person can take over.

## Security model

Issue text, repository code and model output are all treated as untrusted input.

| Control | Purpose |
| --- | --- |
| **Ephemeral containers** | Each ticket gets an isolated filesystem that is destroyed after the run |
| **Network egress allowlist** | Restricts where code in the sandbox can send data |
| **Scoped tokens injected at runtime** | Limits what a leaked token can do, and keeps secrets out of container images |
| **Read-only mounts** | Prevents a run from modifying shared assets |
| **CPU, memory and time limits** | Contains runaway processes |
| **Human merge decision** | Airlock opens pull requests but never merges them |

## Design decisions

| Decision | Reasoning |
| --- | --- |
| **Deterministic checks run before AI review** | If a script can give a definite answer, a model shouldn't be paid or trusted to guess it |
| **The Reviewer shares no conversation with the Coder** | A reviewer that inherits the Coder's reasoning is more likely to approve its mistakes |
| **Retries are bounded, then escalated** | A ticket the agent can't solve should reach a person, not consume tokens indefinitely |
| **Each ticket is claimed exclusively** | Parallel workers must not duplicate work or open competing pull requests |
| **Cleanup runs in `finally` blocks** | A failed run must not leak containers or leave its ticket locked |

## Observability and evaluation

Every run emits one structured record:

| Field | What it answers |
| --- | --- |
| `ticket_id` | Which ticket was this? |
| `sandbox_startup_ms` | How much latency does isolation add? |
| `tokens_in`, `tokens_out` | How much model usage did the run consume? |
| `retry_count` | How hard was it to get a passing patch? |
| `test_exit_code` | Did the checks actually pass? |
| `final_status` | Was it delivered or escalated? |

A replayable evaluation harness runs a fixed set of tickets against each version of the system, so changes can be compared on the same work. The headline metric is **pass@1**: the share of tickets resolved on the first attempt, without retries.

## Tech stack

| Area | Technology |
| --- | --- |
| Agents | Claude Agent SDK |
| Isolation | Docker, git worktrees |
| Integration | GitHub API, GitHub Actions |
| Evaluation | Custom replayable harness |

## Project structure

```text
src/airlock/
├── contracts/   Data types shared by both planes
├── control/     Control plane: runs on the host, holds credentials
└── worker/      Execution plane: runs inside the sandbox container
docker/          Sandbox image definitions
evals/           Evaluation harness and tickets
tests/           Unit and integration tests
```

A [unit test](tests/unit/test_plane_boundary.py) fails if either plane imports the other.

## Development

Requires Python 3.12 or later.

```bash
python -m venv .venv
source .venv/bin/activate    # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
pytest
ruff check .
```

## Roadmap

- [x] Architecture and security boundaries
- [ ] Sandbox runner: isolation, limits and guaranteed cleanup
- [ ] Ticket queue: intake, claiming and crash recovery
- [ ] Coder agent and deterministic checks
- [ ] Reviewer agent with a clean context
- [ ] PR publishing, bounded retries and escalation
- [ ] Run telemetry
- [ ] Evaluation harness and published benchmark results
