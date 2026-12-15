"""Operational primitives shared by CLI scripts and the updater sidecar.

This package is **standard-library only** and must never import ``app.config``
at import time.  ``scripts/ops.py`` runs with the system Python on a host that
has not installed the application's dependencies (and whose deployment ``.env``
would make ``Settings()`` reject unknown keys).  Keep the same constraint as
``app.updater.versionstate``: importing any module here must not pull in the
server configuration chain.
"""

from __future__ import annotations

__all__ = [
    "archive",
    "backup",
    "compose",
    "envfile",
    "health",
    "release",
    "restore",
    "services",
]
