# Copy files into the sandbox instead of mounting them

A sandbox needs the repository's files. The usual approach is to mount a folder from the host, which is faster and makes the result easy to collect.

We copy the files in instead, as a tar archive, into storage that exists only while the container runs. With a mounted folder, untrusted code could leave behind a changed Git configuration, a hook or a link to another path, and the control plane would then act on it while holding credentials.

This also allows a simple policy: a sandbox that shares any host file is refused.

## Consequences

- Results must be passed out as data, such as the text of a patch, and treated as untrusted.
- Files are held in memory, so a large repository needs a higher memory limit.
- Every job pays for the copy. `startup_ms` includes it, so the cost stays visible.
- Each sandbox runs one command. Nothing carries over to the next one unless the control plane passes it on.
- Containers share the host's kernel, so a kernel flaw could still allow an escape. Running untrusted tickets from strangers would need stronger isolation, such as gVisor or a virtual machine.
