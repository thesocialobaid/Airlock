"""Control plane: trusted orchestration that runs on the host.

Holds credentials, so it must never execute code from a target repository.
It reaches the worker only by launching containers, never by importing it.
"""
