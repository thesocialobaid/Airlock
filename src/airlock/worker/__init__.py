"""Execution plane: code that runs inside the sandbox container.

Everything here is assumed compromised once a run starts. It must not import
the control plane or expect long-lived credentials.
"""
