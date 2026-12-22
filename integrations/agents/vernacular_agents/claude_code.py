"""Claude Code hooks: SessionStart -> snapshot, UserPromptSubmit -> Map, Stop -> Gate.

Schema per https://code.claude.com/docs/en/hooks (verified 2026-12-02):

* settings: ``.claude/settings.json`` (project, shared), ``.claude/settings.local.json`` (project,
  not committed), ``~/.claude/settings.json`` (user). Structure: ``{"hooks": {EVENT: [{"matcher":
  ..., "hooks": [{"type": "command", "command": ..., "timeout": seconds}]}]}}``; ``matcher`` is
  optional (omitted = every occurrence).
* stdin: JSON with ``session_id``, ``transcript_path``, ``cwd``, ``hook_event_name``, plus
  ``source`` (SessionStart: startup|resume|clear|compact|fork), ``prompt`` (UserPromptSubmit),
  ``stop_hook_active`` / ``last_assistant_message`` (Stop).
* output: exit 0 + JSON on stdout. Context: ``{"hookSpecificOutput": {"hookEventName": EVENT,
  "additionalContext": "..."}}``. Stop: ``{"decision": "block", "reason": "..."}`` keeps Claude
  working with ``reason`` as the explanation (same routing as exit code 2 + stderr).
  Any other non-zero exit is a non-blocking error (shown as a hook error notice).
* loop guard: ``stop_hook_active`` is true when Claude is already continuing because of a stop
  hook; Claude Code also caps consecutive stop-hook continuations at 8. We rely on the Gate's
  own per-turn budget (2 rejections, persisted on disk); if that state is missing while
  ``stop_hook_active`` is true we accept rather than risk a loop.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from . import launcher_command
from .core import Project, read_stdin_json
from .settings_io import _ours, load_json, write_json

AGENT = "claude-code"
EVENTS = {  # event -> (our subcommand, timeout seconds)
    "SessionStart": ("session-start", 60),
    "UserPromptSubmit": ("user-prompt-submit", 30),
    "Stop": ("stop", 180),
}
SESSION_HINT = ("Vernacular is active in this repository. Before writing a new helper, check whether the "
                "codebase already has one (a Map of relevant existing functions is added to each request). "
                "When you finish, a reuse check compares your new functions with existing ones; if it says "
                "one duplicates an existing function, call the existing one, or add "
                "`# vernacular: keep <specific reason>` above your def if it must stay.")


def settings_path(root: Path, shared: bool = False) -> Path:
    return root / ".claude" / ("settings.json" if shared else "settings.local.json")


def install(root: Path, shared: bool = False, settings_file: Path | None = None) -> Path:
    path = settings_file or settings_path(root, shared)
    data = load_json(path)
    hooks = data.setdefault("hooks", {})
    for event, (sub, timeout) in EVENTS.items():
        groups = [g for g in hooks.get(event, []) if not _group_is_ours(g)]
        groups.append({"hooks": [{"type": "command", "command": launcher_command("hook", AGENT, sub),
                                  "timeout": timeout}]})
        hooks[event] = groups
    write_json(path, data)
    return path


def uninstall(root: Path, shared: bool = False, settings_file: Path | None = None) -> Path | None:
    path = settings_file or settings_path(root, shared)
    if not path.is_file():
        return None
    data = load_json(path)
    hooks = data.get("hooks", {})
    for event in list(hooks):
        hooks[event] = [g for g in hooks[event] if not _group_is_ours(g)]
        if not hooks[event]:
            del hooks[event]
    if not hooks:
        data.pop("hooks", None)
    write_json(path, data)
    return path


def _group_is_ours(group: dict) -> bool:
    return any(_ours(h.get("command")) for h in group.get("hooks", []) if isinstance(h, dict))


def _project(payload: dict) -> Project:
    return Project.find(os.environ.get("CLAUDE_PROJECT_DIR") or payload.get("cwd") or os.getcwd())


def _emit(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj))
    sys.stdout.flush()


def session_start(payload: dict) -> int:
    proj = _project(payload)
    if not proj.initialized:
        return 0
    sid = str(payload.get("session_id") or "default")
    fresh = payload.get("source", "startup") in ("startup", "clear")
    proj.start_session(AGENT, sid, fresh=fresh)
    _emit({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": SESSION_HINT}})
    return 0


def map_context(proj: Project, prompt: str) -> str:
    cfg = proj.config["map"]
    words = prompt.split()
    if not cfg.get("enabled", True) or len(words) < int(cfg.get("min_prompt_words", 4)) or prompt.lstrip().startswith("/"):
        return ""
    text, _rec = proj.map_text(prompt)
    return text.strip()


def user_prompt_submit(payload: dict) -> int:
    proj = _project(payload)
    if not proj.initialized:
        return 0
    sid = str(payload.get("session_id") or "default")
    if proj.config["gate"].get("enabled", True):
        proj.begin_turn(AGENT, sid)
    ctx = map_context(proj, str(payload.get("prompt") or ""))
    if ctx:
        _emit({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": ctx}})
    return 0


def stop(payload: dict) -> int:
    proj = _project(payload)
    if not proj.initialized or not proj.config["gate"].get("enabled", True):
        return 0
    sid = str(payload.get("session_id") or "default")
    state = proj.session_dir(AGENT, sid) / "turn" / "gate.pkl"
    if payload.get("stop_hook_active") and not state.is_file():
        return 0   # continuing because of some stop hook, and we hold no state for this turn: never loop
    msg, _gate = proj.turn_gate_check(AGENT, sid)
    if msg:
        _emit({"decision": "block", "reason": msg})
    return 0


HANDLERS = {"session-start": session_start, "user-prompt-submit": user_prompt_submit, "stop": stop}


def run_hook(event: str) -> int:
    return HANDLERS[event](read_stdin_json())
