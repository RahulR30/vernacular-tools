"""``vernacular`` command line.

    vernacular init [--agent claude-code|cursor|pre-commit|mcp ...] [--repo PATH]
    vernacular map "<task>" [--json] [--search]
    vernacular check [--against auto|session|head|DIR] [--json] [PATH ...]
    vernacular snapshot
    vernacular uninstall
    vernacular mcp [--repo PATH]                        (stdio MCP server)
    vernacular hook <agent> <event>                     (called by the installed hooks)
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import traceback
from pathlib import Path

from . import __version__, launcher_argv
from .core import Project, detect_probe_python, detect_source_root

AGENTS = ("claude-code", "cursor", "pre-commit", "mcp")


def _p(*a, **k):
    print(*a, **k, flush=True)


# ----------------------------------------------------------------------------- commands


def _probe_missing(python: str, mods=("numpy",)) -> list[str]:
    """Modules the Gate's probe runner needs that ``python`` cannot import."""
    import subprocess
    out = []
    for m in mods:
        try:
            r = subprocess.run([python, "-c", f"import {m}"], capture_output=True, timeout=60)
            if r.returncode != 0:
                out.append(m)
        except (OSError, subprocess.SubprocessError):
            out.append(m)
    return out


def cmd_init(a) -> int:
    root = Path(a.repo or os.getcwd()).resolve()
    proj = Project(Project.find(root).root if not a.repo else root)
    cfg = json.loads(json.dumps(proj.config))   # defaults + detected source root on first init
    cfg["source_root"] = a.source_root or cfg.get("source_root") or detect_source_root(proj.root)
    cfg["probe_python"] = a.probe_python or cfg.get("probe_python") or detect_probe_python(proj.root)
    agents = a.agent or ["claude-code"]
    cfg["agents"] = sorted(set(cfg.get("agents") or []) | set(agents))
    proj.save_config(cfg)
    _p(f"vernacular {__version__}: {proj.root}")
    _p(f"  source root : {proj.workspace}")
    _p(f"  probe python: {proj.probe_python}  (the Gate runs your functions with this interpreter)")
    missing = _probe_missing(proj.probe_python)
    if missing:
        _p(f"  WARNING     : the probe python cannot import {', '.join(missing)}. The Gate needs it to run your")
        _p(f"                functions, and without it every check passes silently. Fix: `{proj.probe_python} -m pip")
        _p(f"                install {' '.join(missing)}`, or re-run init with --probe-python pointing at an")
        _p(f"                interpreter that has it.")

    t0 = time.time()
    snap = proj.start_session("cli", "init", fresh=True)
    idx = proj.index(snap)
    from vernacular.map.index import build_index
    n_map = len(build_index(proj.workspace).entries)
    _p(f"  indexed     : {len(idx.funcs)} functions for the Gate, {n_map} entries for the Map "
       f"({time.time() - t0:.1f}s)")
    if not idx.funcs:
        _p("  warning     : no Python functions found under the source root; pass --source-root")

    for agent in agents:
        if agent == "claude-code":
            from . import claude_code
            path = claude_code.install(proj.root, shared=a.shared)
            _p(f"  claude-code : hooks SessionStart/UserPromptSubmit/Stop -> {path}")
        elif agent == "cursor":
            from . import cursor
            path = cursor.install(proj.root)
            _p(f"  cursor      : hooks sessionStart/beforeSubmitPrompt/stop -> {path} (best effort)")
            if "mcp" not in agents:
                _p("                tip: add --agent mcp so Cursor can query the Map (find_existing)")
        elif agent == "pre-commit":
            from . import precommit
            try:
                path = precommit.install(proj.root, force=a.force)
                _p(f"  pre-commit  : git hook -> {path} (best effort)")
            except (FileExistsError, RuntimeError) as e:
                _p(f"  pre-commit  : {e}")
        elif agent == "mcp":
            for path in install_mcp(proj.root, cursor="cursor" in agents):
                _p(f"  mcp         : server 'vernacular' -> {path}")
    _p("Done. Everything stays on this machine; state lives in .vernacular/ (git-excluded).")
    return 0


def install_mcp(root: Path, cursor: bool = False) -> list[Path]:
    from .settings_io import load_json, write_json
    entry = {"command": launcher_argv()[0], "args": [*launcher_argv()[1:], "mcp", "--repo", str(root)]}
    out = []
    targets = [root / ".mcp.json"] + ([root / ".cursor" / "mcp.json"] if cursor else [])
    for path in targets:
        data = load_json(path)
        data.setdefault("mcpServers", {})["vernacular"] = entry
        write_json(path, data)
        out.append(path)
    return out


def cmd_uninstall(a) -> int:
    proj = Project.find(a.repo)
    from . import claude_code, cursor, precommit
    from .settings_io import load_json, write_json
    for shared in (False, True):
        p = claude_code.uninstall(proj.root, shared=shared)
        if p:
            _p(f"removed Claude Code hooks from {p}")
    if cursor.uninstall(proj.root):
        _p("removed Cursor hooks")
    if precommit.uninstall(proj.root):
        _p("removed git pre-commit hook")
    for path in (proj.root / ".mcp.json", proj.root / ".cursor" / "mcp.json"):
        if path.is_file():
            data = load_json(path)
            if data.get("mcpServers", {}).pop("vernacular", None) is not None:
                write_json(path, data)
                _p(f"removed MCP server from {path}")
    _p(f"(state in {proj.dir} left in place; delete it to remove everything)")
    return 0


def cmd_map(a) -> int:
    proj = Project.find(a.repo)
    task = " ".join(a.task)
    if a.search:
        rows = proj.find_existing(task, k=a.k)
        if a.json:
            _p(json.dumps(rows, indent=1))
        else:
            for r in rows:
                _p(f"{r['qname']}{r['signature']}  # {r['doc']} [{r['location']}]")
        return 0
    text, rec = proj.map_text(task)
    if a.json:
        _p(json.dumps(rec, indent=1))
    else:
        _p(text.rstrip())
        _p(f"\n[{rec['n_index']} indexed, {rec['n_shown']} shown, ~{rec['tokens_est']} tokens, {rec['seconds']:.2f}s]")
    return 0


def cmd_snapshot(a) -> int:
    proj = Project.find(a.repo)
    if not proj.initialized:
        _p("not initialized: run `vernacular init` first", file=sys.stderr)
        return 2
    snap = proj.start_session("cli", a.name, fresh=True)
    _p(f"snapshot: {snap}  (`vernacular check` now compares against it)")
    return 0


def cmd_check(a) -> int:
    proj = Project.find(a.repo)
    res = proj.check(against=a.against, paths=a.paths or None)
    if a.json:
        _p(json.dumps(res, indent=1, default=str))
    elif res.get("error"):
        _p(res["error"], file=sys.stderr)
        return 2
    else:
        ch = res.get("changed") or {}
        n = len(ch.get("new", [])) + len(ch.get("changed", [])) + len(ch.get("copied", {}))
        _p(f"baseline: {res['baseline']}  new/changed functions: {n}"
           f"  ({res['latency_s']:.1f}s)")
        if res["message"]:
            _p(res["message"])
        else:
            for d in res["duplicates"]:
                _p(f"ok: {d['new']} ~ {d['existing']} ({'justified: ' + d['keep_reason'] if d['justified'] else 'resolved'})")
            err = (res.get("detector") or {}).get("error")
            if err:
                _p(f"the Gate could not run its checks ({err}); nothing was blocked")
            else:
                _p("no blocking duplicates")
    if res.get("error"):
        return 2
    return 1 if any(d["blocking"] for d in res["duplicates"]) else 0


def cmd_mcp(a) -> int:
    from .mcp_server import main
    return main(a.repo)


def cmd_hook(a) -> int:
    try:
        if a.agent == "claude-code":
            from .claude_code import run_hook
            return run_hook(a.event)
        if a.agent == "cursor":
            from .cursor import run_hook
            return run_hook(a.event)
        if a.agent == "pre-commit":
            from .precommit import run
            return run()
        raise SystemExit(f"unknown agent {a.agent}")
    except Exception as e:  # noqa: BLE001 - a hook must fail open, visibly
        if os.environ.get("VERNACULAR_STRICT"):
            raise
        sys.stderr.write(f"vernacular {a.agent} {a.event}: {type(e).__name__}: {e} (check skipped)\n")
        try:
            log = Project.find().dir / "errors.log"
            if log.parent.is_dir():
                with log.open("a") as fh:
                    fh.write(f"{time.ctime()} {a.agent} {a.event}\n{traceback.format_exc()}\n")
        except OSError:
            pass
        return 1  # non-blocking error for Claude Code; the commit/turn proceeds


# ----------------------------------------------------------------------------- parser


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="vernacular", description="Reuse check for coding agents (local).")
    ap.add_argument("--version", action="version", version=f"vernacular {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("init", help="index the repo, write .vernacular/config.json, install hooks")
    p.add_argument("--repo", default=None)
    p.add_argument("--agent", action="append", choices=AGENTS,
                   help="integration to install (repeatable; default claude-code)")
    p.add_argument("--shared", action="store_true",
                   help="Claude Code: write .claude/settings.json (committed) instead of settings.local.json")
    p.add_argument("--source-root", default=None, help="directory holding your packages (default: auto)")
    p.add_argument("--probe-python", default=None, help="interpreter with your repo's dependencies")
    p.add_argument("--force", action="store_true", help="pre-commit: replace an existing hook")
    p.set_defaults(fn=cmd_init)

    p = sub.add_parser("uninstall", help="remove every hook/MCP entry vernacular installed")
    p.add_argument("--repo", default=None)
    p.set_defaults(fn=cmd_uninstall)

    p = sub.add_parser("map", help="print the Map (existing functions relevant to a task)")
    p.add_argument("task", nargs="+")
    p.add_argument("--repo", default=None)
    p.add_argument("--json", action="store_true")
    p.add_argument("--search", action="store_true", help="plain search (what MCP find_existing returns)")
    p.add_argument("-k", type=int, default=10)
    p.set_defaults(fn=cmd_map)

    p = sub.add_parser("check", help="run the Gate on the working tree vs a snapshot")
    p.add_argument("paths", nargs="*", help="only report new functions in these files/dirs")
    p.add_argument("--repo", default=None)
    p.add_argument("--against", default="auto", help="auto (session snapshot, else HEAD) | session | head | DIR")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_check)

    p = sub.add_parser("snapshot", help="take a session-start snapshot (baseline for `check`)")
    p.add_argument("--repo", default=None)
    p.add_argument("--name", default="manual")
    p.set_defaults(fn=cmd_snapshot)

    p = sub.add_parser("mcp", help="run the MCP server on stdio")
    p.add_argument("--repo", default=None)
    p.set_defaults(fn=cmd_mcp)

    p = sub.add_parser("hook", help=argparse.SUPPRESS)
    p.add_argument("agent", choices=["claude-code", "cursor", "pre-commit"])
    p.add_argument("event")
    p.set_defaults(fn=cmd_hook)
    return ap


def main(argv: list[str] | None = None) -> int:
    a = parser().parse_args(argv)
    try:
        return a.fn(a)
    finally:
        eq = sys.modules.get("vernacular.gate.equiv")
        if eq is not None:
            try:
                eq.shutdown_servers()
            except Exception:  # noqa: BLE001
                pass
