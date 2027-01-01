"""The egress proxy: trusted code that runs in its own container beside a sandbox.

It uses only the standard library and imports no other part of Airlock, so its image
contains nothing but Python and this folder.
"""
