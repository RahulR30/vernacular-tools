"""Launcher the installed hooks and MCP configs run: ``python vernacular_cli.py <command> ...``.

Works without installing anything (it puts this directory on sys.path); ``pip install -e
integrations/agents`` additionally gives you a ``vernacular`` command on PATH."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from vernacular_agents.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
