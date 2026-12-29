# Use leases for efficiency and conditional writes for correctness

A worker can die at any moment, so ticket ownership has to expire by itself. Expiry creates a second problem: a worker that was only paused can wake up after it has been replaced and carry on. No lock can prevent this, because the pause can fall between checking the lock and acting on it.

We therefore treat the lease only as a way to avoid duplicate work. Correctness comes from making each write conditional at the place it lands:

- **Ticket database:** a write succeeds only if its attempt number is current and its lease has not lapsed.
- **Git branch:** a push succeeds only if the branch has not moved since the worker read it. The worker reads the branch first and checks its lease second. This order means a replaced worker either fails the check or finds that its replacement has already moved the branch.
- **Pull request:** each ticket has one fixed branch name, and Airlock looks for an existing pull request before creating one. A lost reply is resolved by looking again.

Escalation follows the same rules. A ticket that runs out of attempts can still be claimed, and is finished only once a person has been told, so a crash in between is recovered like any other.

Recovery restarts from the last completed step in a new sandbox. It never resumes inside an old one, whose state is unknown.

## Alternatives considered

- **A lock without expiry:** a dead worker would hold its ticket forever.
- **A separate branch for each attempt:** this removes the push race, but two attempts could then open two pull requests.
- **A queue service such as Redis:** it would add a system to operate without solving the paused worker problem. SQLite is enough while all workers run on one host.

## Consequences

- Branches under `airlock/` belong to Airlock. Recovery may replace commits that a person pushed there before the ticket was recorded as delivered. We accept this while Airlock has a single user, because it guarantees that the pull request contains exactly what the Reviewer approved. Revisit it before a team uses Airlock: recovery should then stop and escalate when it finds a commit it did not make.
- The database must be on a local disk, not in a network or cloud-synced folder.
- Attempt numbers must never be reset, because they decide which worker is current.
- A crash uses up an attempt, even if the patch was not at fault. An unnecessary escalation costs a person a few minutes, but a ticket that crashes every worker would otherwise retry forever.
