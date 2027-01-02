# Airlock

**A headless software factory that turns backlog tickets into tested, reviewed pull requests, using AI agents confined to disposable sandboxes.**

![Status](https://img.shields.io/badge/status-design%20phase-orange)
![Sandbox](https://img.shields.io/badge/sandbox-Docker-2496ED?logo=docker&logoColor=white)
![Delivery](https://img.shields.io/badge/delivery-GitHub%20PRs-181717?logo=github&logoColor=white)

[System design](#system-design) · [Workflow](#workflow) · [Security model](#security-model) · [Lessons from EIM1](#lessons-from-the-eim1-incident) · [Design decisions](#design-decisions) · [Evaluation](#observability-and-evaluation) · [Roadmap](#roadmap)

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
        checks["<b>Tests and lint</b><br/>evidence decides"]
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

1. **Claim.** A worker takes a lease on the ticket, which expires unless the worker keeps renewing it.
2. **Isolate.** The orchestrator starts a fresh container with its own copy of the repository, resource limits and scoped token.
3. **Code.** The Coder agent reads the issue and the repo's rules, then writes a patch.
4. **Verify.** The patch is first [checked for secrets and risky changes](docs/adr/0006-check-before-pushing.md), such as edited workflows. Then tests and lint run in a fresh sandbox. The result is [judged by evidence](docs/adr/0005-evidence-not-exit-codes.md), not by the agent's account of it: every test that passed before must be seen to pass again.
5. **Review.** A separate Reviewer agent audits the raw diff against the acceptance criteria and security rules.
6. **Deliver.** The control plane opens the pull request. A human makes the merge decision.
7. **Clean up.** The container is removed and the ticket is released. If the run was killed before it could clean up, its lease expires and the reaper removes what it left behind.

A failed check or review sends the ticket back to the Coder, with a fixed budget of 2–3 retries. Once that is spent, Airlock opens a draft PR with the failure logs so a person can take over.

[How a ticket moves through Airlock](docs/workflow.md) shows every state, and which parts are built.

## Security model

Issue text, repository code and model output are all treated as untrusted input.

| Control | Purpose |
| --- | --- |
| **Trusted intake** | Only issues approved by someone with write access are queued. An edit after approval cancels it, and suspicious text goes back to a person |
| **Ephemeral containers** | Each ticket gets an isolated filesystem that is destroyed after the run |
| **Egress denied by default** | Containers have no network unless a run needs the model. Then the [only way out is a proxy](docs/adr/0004-one-guarded-way-out.md) that allows one kind of API call, enforced by Docker rather than by a prompt |
| **API key kept out of the sandbox** | The proxy adds the key to each request, so there is no key in the sandbox to steal |
| **Scoped tokens injected at runtime** | Limits what a leaked token can do, and keeps secrets out of container images |
| **A second kernel** | Sandboxes [require gVisor](docs/adr/0003-require-gvisor.md), so untrusted code never talks directly to the host's kernel |
| **Nothing shared with the host** | Files are [copied in, not mounted](docs/adr/0002-copy-files-into-the-sandbox.md), so a run cannot change or plant files on the host |
| **Patch check before any push** | Patches with secrets are never pushed, not even as a draft. Changes to workflows, dependencies and other sensitive files go to a person |
| **Original tests and settings** | A patch is checked with the tests and configuration from before it, so the agent cannot weaken its own exam |
| **Planted test** | Every run includes a hidden test that must fail. If it doesn't, the results were forged and a person is called |
| **CPU, memory and time limits** | Contains runaway processes |
| **Policy checked before launch** | The runner refuses to start a container that is missing any of these controls, so one configuration change can't switch them off |
| **CI without secrets** | Pull requests run agent-written code on GitHub, outside the sandbox, so the [workflow](.github/workflows/ci.yml) has no secrets and read-only access |
| **Human merge decision** | Airlock opens pull requests but never merges them, and no agent approves its own work |

## Lessons from the EIM1 incident

In December 2026, OpenAI shut down its internal EIM1 agents after one person's configuration change gave their sandbox internet access. A monitor flagged the change but didn't alert anyone, because the user had requested it. Researchers found it by chance rather than through an alert. I broke down what failed in [*Here's What Actually Broke in OpenAI's EIM1 Incident*](https://www.linkedin.com/pulse/skip-ai-wedding-headlines-heres-what-actually-broke-eim1-obaidullah-hdnef/). Airlock is designed so that each of those failures is blocked by a control that doesn't depend on a prompt or a person's good judgment.

| What failed in EIM1 | How Airlock handles it |
| --- | --- |
| The person who requested an override also approved it | No agent approves its own work: the Reviewer checks the Coder, and a human merges. Changes to sandbox policy go through code review |
| The no-internet rule lived in a config file that one person could change | Egress is denied at the network layer. The runner checks what Docker actually set up, refuses to launch if it breaks policy, and checks again when the job ends |
| Agents could put off a failing task | Progress is a state machine in the orchestrator: checks pass, or the run retries or stops. No agent can defer a failing check |
| Agents shared one unbounded message board | The Coder and Reviewer share no conversation, and every run has fixed token and retry budgets |
| Drift was found by chance, not by an alert | Telemetry tracks task outcomes, not just cost and latency, so a falling resolution rate raises an alert |

## Design decisions

| Decision | Reasoning |
| --- | --- |
| **Deterministic checks run before AI review** | If a script can give a definite answer, a model shouldn't be paid or trusted to guess it |
| **The Reviewer shares no conversation with the Coder** | A reviewer that inherits the Coder's reasoning is more likely to approve its mistakes |
| **Retries are bounded, then escalated** | A ticket the agent can't solve should reach a person, not consume tokens indefinitely |
| **Each ticket is claimed exclusively** | Parallel workers must not duplicate work or open competing pull requests. [How this holds when a worker is paused](docs/adr/0001-leases-and-conditional-writes.md) |
| **Cleanup runs in `finally` blocks, backed by leases and a reaper** | `finally` handles ordinary failures, but never runs after a power cut or a killed process |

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

Cost and latency can look healthy while agents make no real progress, so alerts are based on outcomes: a falling resolution rate or a rising escalation rate.

A replayable evaluation harness runs a fixed set of tickets against each version of the system, so changes can be compared on the same work. The headline metric is **pass@1**: the share of tickets resolved on the first attempt, without retries.

## Tech stack

| Area | Technology |
| --- | --- |
| Agents | Claude Agent SDK |
| Isolation | Docker |
| Integration | GitHub API, GitHub Actions |
| Evaluation | Custom replayable harness |

## Project structure

```text
src/airlock/
├── contracts/   Data types shared by both planes
├── control/     Control plane: runs on the host, holds credentials
├── proxy/       Egress proxy: a sandbox's only way out
└── worker/      Execution plane: runs inside the sandbox container
docker/          Image definitions
evals/           Evaluation harness and tickets
tests/           Unit and integration tests
```

A [unit test](tests/unit/test_plane_boundary.py) fails if the planes or the proxy import each other.

## Development

Requires Python 3.12 or later.

```bash
python -m venv .venv
source .venv/bin/activate    # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
python -m airlock.control.images    # build the container images (needs Docker)
pytest
ruff check .
```

## Roadmap

- [x] Architecture and security boundaries
- [x] Project skeleton with an enforced boundary between the planes
- [x] CI: lint, unit and Docker tests on every pull request
- [x] Sandbox runner: isolation, limits, guaranteed cleanup and pre-launch policy check
- [x] Ticket claiming, crash recovery and idempotent publishing logic
- [x] Trusted ticket intake from GitHub issues
- [x] Egress proxy: one allowed API call, a token budget, and a key the sandbox never sees
- [x] Deterministic checks: lint and tests on each patch, compared with the original code
- [x] Patch check: only commits without secrets or risky changes can be pushed
- [ ] Coder agent
- [ ] Reviewer agent with a clean context
- [ ] GitHub pull request client, and escalation as a draft PR
- [ ] Run telemetry and outcome-based alerts
- [ ] Evaluation harness and published benchmark results
