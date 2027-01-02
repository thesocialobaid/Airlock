# Glossary

**Ticket**: One GitHub issue that Airlock has been asked to resolve.

**Intake**: Deciding which GitHub issues become tickets.

**Approval**: A maintainer's label saying that Airlock may work on an issue as it is currently written.

**Held issue**: An approved issue that intake will not queue until a person looks at it.

**Override**: A maintainer's label saying that suspicious text in an issue is a false alarm.

**Claim**: One worker's temporary ownership of a ticket.

**Lease**: The time limit on a claim. It lapses unless the worker keeps renewing it.

**Sandbox**: A locked-down container that runs one job and is then thrown away.

**Job**: One command to run in a sandbox, with its files and limits.

**Result**: What Airlock measured when a job ran. It never depends on what the command claims.

**Egress**: Anything that leaves a sandbox over the network.

**Egress proxy**: The only thing a sandbox can reach. It allows one kind of model request, adds the API key and counts tokens.

**Route**: One run's private network and its egress proxy.

**Patch check**: Deciding whether a patch is safe to push, by reading it. Whether it works is a separate question.

**Safe commit**: One exact commit that passed the patch check. Nothing else can be pushed.

**Plan**: How to check one repository: its image, commands and limits. It comes from Airlock's settings, never from the patch.

**Baseline**: How the checks went on the original code. A patch is compared with it.

**Planted test**: A test that Airlock adds and that must fail. If it doesn't, the results were forged.

**Flaky test**: One that fails at random, even on the original code.

**Attempt**: The number of times a ticket has been claimed. It only ever rises, so a higher attempt always replaces a lower one.

**Run**: Everything done under one claim. It is identified by its ticket and attempt.

**Paused worker**: A worker that stops for longer than its lease, then continues without knowing it was replaced.

**Work**: A patch, along with the commit it produces.

**Failed work**: The latest patch that failed its checks or review, kept so a person can see it.

**Dead run**: A run whose lease has lapsed or been given up.

**Reaping**: Removing the containers and networks of dead runs.

**Needs escalation**: A ticket that has used up its attempts, but no person has been told yet.

**Escalated**: A ticket that has been handed to a person.
