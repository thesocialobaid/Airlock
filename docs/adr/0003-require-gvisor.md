# Require gVisor for sandboxes

A container shares the host's kernel, so one kernel flaw could let untrusted code escape. We run sandboxes under gVisor, which answers the code's system calls itself and passes only a small set on to the real kernel.

The runner requires gVisor by default and fails if it is missing. A weaker runtime has to be named in the code that starts the job, so it cannot be used by accident.

## Alternatives considered

- **Hardened Docker only:** simpler, but a single kernel flaw defeats it.
- **MicroVMs (Firecracker, Kata):** stronger, because the boundary is enforced by hardware. They need virtualization support on the host and more setup. We would move to them before running tickets from strangers at scale.

## Consequences

- Real runs need a Linux host. Docker Desktop on Windows and macOS does not include gVisor, so development there uses `runc`, and only for tickets the developer wrote.
- gVisor's own memory and processes count towards the job's limits, so limits cannot be very small.
- Going over the memory or process limit may end the whole sandbox rather than one command. The job is still reported as failed.
- gVisor can have flaws too. Sandboxes therefore still get every other control, and never hold secrets. The host should be a dedicated machine with nothing else of value on it.
