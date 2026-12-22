"""MCP server (stdio) exposing the Map and the Gate to any MCP-capable agent.

Tools:
  find_existing(query, k=10)      existing functions matching a description (Map entries)
  check_duplicates(paths=None)    Gate findings: new functions in the working tree that behave like
                                  existing ones (vs the session-start snapshot, else git HEAD)

Works with the official ``mcp`` Python SDK, 1.x (``FastMCP``) or 2.x (``MCPServer``).
"""
from __future__ import annotations

import os
from pathlib import Path

from .core import Project

INSTRUCTIONS = ("Vernacular knows the existing functions of this repository. Before writing a helper, call "
                "find_existing with a short description of what you need; reuse a match instead of "
                "rewriting it. Before finishing, call check_duplicates; for each blocking duplicate, call "
                "the existing function, or add `# vernacular: keep <specific reason>` above your def.")


def _server_class():
    try:
        from mcp.server.mcpserver import MCPServer   # mcp >= 2
        return MCPServer
    except ImportError:
        from mcp.server.fastmcp import FastMCP       # mcp 1.x
        return FastMCP


def build_server(repo: str | os.PathLike | None = None):
    proj = Project.find(repo or os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd())
    server = _server_class()("vernacular", instructions=INSTRUCTIONS)

    @server.tool()
    def find_existing(query: str, k: int = 10) -> dict:
        """Find existing functions/classes in this repository that match a description of what you
        need (e.g. "mean of a list ignoring NaN"). Returns qualified name, signature, first doc line
        and file:line, best match first. Call one instead of writing your own version."""
        k = max(1, min(int(k), 50))
        return {"repo": str(proj.root), "entries": proj.find_existing(query, k)}

    @server.tool()
    def check_duplicates(paths: list[str] | None = None) -> dict:
        """Check new or changed functions in the working tree against the existing code. Each
        duplicate names your function, the existing one it behaves like, and the evidence.
        ``paths`` (repo-relative files or directories) restricts the report. Blocking duplicates:
        call the existing function, or add `# vernacular: keep <specific reason>` above your def."""
        res = proj.check(paths=paths)
        res.pop("baseline_dir", None)
        return res

    server._vernacular_project = proj  # for tests
    return server


def main(repo: str | None = None) -> int:
    build_server(repo).run()
    return 0
