"""Which Python the Gate's sandboxed probes run under, and what they can import.

By default probes use the current interpreter. When the code under test needs a different
environment (e.g. RepoReuse's per-repository conda envs, where the library's compiled
dependencies live), set ``VERNACULAR_PROBE_PYTHON`` to that interpreter. The vernacular
package itself is always put on the probe's PYTHONPATH, so it need not be installed there.
"""
from __future__ import annotations

import os
import sys

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def probe_python() -> str:
    return os.environ.get("VERNACULAR_PROBE_PYTHON") or sys.executable


def with_project_path(pythonpath: str) -> str:
    """PYTHONPATH with the vernacular project root appended (once)."""
    parts = [p for p in pythonpath.split(os.pathsep) if p]
    if PROJECT_ROOT not in parts:
        parts.append(PROJECT_ROOT)
    return os.pathsep.join(parts)


def self_modules() -> frozenset[str]:
    """Extra modules to treat as the agent's own code ("self"), besides the ``ext`` package.

    RepoReuse keeps the agent's earlier-round modules at normal repository paths (each round's
    ``submit_to``), so its adapters set ``VERNACULAR_SELF_MODULES`` (comma-separated dotted module
    names) for the duration of a Map/Gate call."""
    raw = os.environ.get("VERNACULAR_SELF_MODULES", "")
    return frozenset(m.strip() for m in raw.split(",") if m.strip())


def is_self_module(mod: str, package: str = "ext") -> bool:
    return mod.split(".")[0] == package or mod in self_modules()
