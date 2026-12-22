"""Idempotent merge of our hook entries into an agent's JSON config (other entries are kept)."""
from __future__ import annotations

import json
from pathlib import Path

MARK = "vernacular_cli.py"   # every command we install runs the launcher; used to find our entries


def load_json(path: Path) -> dict:
    if not path.is_file() or not path.read_text().strip():
        return {}
    data = json.loads(path.read_text())
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected a JSON object")
    return data


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n")


def _ours(cmd: object) -> bool:
    return isinstance(cmd, str) and MARK in cmd
