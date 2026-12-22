"""Cursor hooks (best effort): sessionStart -> snapshot, beforeSubmitPrompt -> turn snapshot,
stop -> Gate, fed back with ``followup_message``.

Schema as documented at https://cursor.com/docs/agent/hooks (NOT re-verified for this release: the
page was unreachable from our build environment; field names below follow Cursor's published
hooks reference as of late 2025 and should be checked against your Cursor version):

* config: ``.cursor/hooks.json`` (project) or ``~/.cursor/hooks.json`` (user):
  ``{"version": 1, "hooks": {"stop": [{"command": "..."}], ...}}``
* stdin: JSON with ``conversation_id``, ``generation_id``, ``hook_event_name``,
  ``workspace_roots``; ``stop`` adds ``status`` (completed|aborted|error) and ``loop_count``.
* ``stop`` output: ``{"followup_message": "..."}`` makes the agent continue with that message.
* ``beforeSubmitPrompt`` output: ``{"continue": true}``. It cannot add context, so in Cursor the
  Map is served through the MCP server (``find_existing``) instead of being injected per prompt.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from . import launcher_command
from .core import Project, read_stdin_json
from .settings_io import _ours, load_json, write_json

AGENT = "cursor"
EVENTS = {"sessionStart": "session-start", "beforeSubmitPrompt": "before-submit-prompt", "stop": "stop"}


def hooks_path(root: Path) -> Path:
    return root / ".cursor" / "hooks.json"


def install(root: Path, path: Path | None = None) -> Path:
    path = path or hooks_path(root)
    data = load_json(path)
    data.setdefault("version", 1)
    hooks = data.setdefault("hooks", {})
    for event, sub in EVENTS.items():
        entries = [h for h in hooks.get(event, []) if not _ours(h.get("command"))]
        entries.append({"command": launcher_command("hook", AGENT, sub)})
        hooks[event] = entries
    write_json(path, data)
    return path


def uninstall(root: Path, path: Path | None = None) -> Path | None:
    path = path or hooks_path(root)
    if not path.is_file():
        return None
    data = load_json(path)
    hooks = data.get("hooks", {})
    for event in list(hooks):
        hooks[event] = [h for h in hooks[event] if not _ours(h.get("command"))]
        if not hooks[event]:
            del hooks[event]
    write_json(path, data)
    return path


def _project(payload: dict) -> Project:
    roots = payload.get("workspace_roots") or []
    start = roots[0] if roots else (os.environ.get("CURSOR_PROJECT_DIR") or os.getcwd())
    return Project.find(start)


def _sid(payload: dict) -> str:
    return str(payload.get("conversation_id") or payload.get("session_id") or "default")


def _emit(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj))
    sys.stdout.flush()


def session_start(payload: dict) -> int:
    proj = _project(payload)
    if proj.initialized:
        proj.start_session(AGENT, _sid(payload), fresh=True)
    _emit({})
    return 0


def before_submit_prompt(payload: dict) -> int:
    proj = _project(payload)
    if proj.initialized and proj.config["gate"].get("enabled", True):
        if not proj.session_dir(AGENT, _sid(payload)).joinpath("session_snapshot").is_dir():
            proj.start_session(AGENT, _sid(payload), fresh=True)   # sessionStart missing on older Cursor
        proj.begin_turn(AGENT, _sid(payload))
    _emit({"continue": True})
    return 0


def stop(payload: dict) -> int:
    proj = _project(payload)
    status = payload.get("status", "completed")
    if not proj.initialized or not proj.config["gate"].get("enabled", True) or status != "completed":
        _emit({})
        return 0
    msg, _gate = proj.turn_gate_check(AGENT, _sid(payload))
    _emit({"followup_message": msg} if msg else {})
    return 0


HANDLERS = {"session-start": session_start, "before-submit-prompt": before_submit_prompt, "stop": stop}


def run_hook(event: str) -> int:
    return HANDLERS[event](read_stdin_json())
