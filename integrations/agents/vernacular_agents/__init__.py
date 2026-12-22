"""Vernacular for coding agents: CLI, agent hooks (Claude Code, Cursor, git pre-commit) and an MCP server.

Everything runs locally. The Map (ranked list of existing functions) and the Gate (submit-time
duplicate check) come from ``vernacular.map`` and ``vernacular.gate`` in this checkout.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

__version__ = "0.1.0"

# vernacular/ (the Map and Gate) lives at the checkout root, three levels up from this package.
VERN_ROOT = Path(os.environ.get("VERNACULAR_ROOT") or Path(__file__).resolve().parents[3])
if str(VERN_ROOT) not in sys.path:
    sys.path.insert(0, str(VERN_ROOT))

# The command every installed hook runs: this interpreter + the launcher next to this package.
LAUNCHER = Path(__file__).resolve().parents[1] / "vernacular_cli.py"


def launcher_argv() -> list[str]:
    return [sys.executable, str(LAUNCHER)]


def launcher_command(*args: str) -> str:
    """Shell command line for hook configs (quoted absolute paths)."""
    import shlex
    return " ".join(shlex.quote(a) for a in [*launcher_argv(), *args])
