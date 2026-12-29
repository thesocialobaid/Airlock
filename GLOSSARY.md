# Glossary

**Ticket**: One GitHub issue that Airlock has been asked to resolve.

**Claim**: One worker's temporary ownership of a ticket.

**Lease**: The time limit on a claim. It lapses unless the worker keeps renewing it.

**Attempt**: The number of times a ticket has been claimed. It only ever rises, so a higher attempt always replaces a lower one.

**Run**: Everything done under one claim. It is identified by its ticket and attempt.

**Paused worker**: A worker that stops for longer than its lease, then continues without knowing it was replaced.

**Work**: A patch, along with the commit it produces.

**Failed work**: The latest patch that failed its checks or review, kept so a person can see it.

**Dead run**: A run whose lease has lapsed or been given up.

**Reaping**: Removing the containers and worktrees of dead runs.

**Needs escalation**: A ticket that has used up its attempts, but no person has been told yet.

**Escalated**: A ticket that has been handed to a person.
