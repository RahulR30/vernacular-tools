"""Generic git pre-commit hook (best effort, any agent that commits: Codex, Aider, Copilot agent, ...).

Baseline: the .py files of HEAD. Checked: the working tree (not only the staged changes).
A rejection aborts the commit (exit 1) and prints the Gate's message on stderr, which agents that
run ``git commit`` themselves see as the command's output. The 2-rejection budget is kept per
HEAD commit: the third attempt on the same HEAD goes through. ``git commit --no-verify`` skips it.
"""
from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path

from . import launcher_command
from .core import Project

AGENT = "pre-commit"
MARK = "# installed by vernacular"


def hooks_dir(root: Path) -> Path:
    out = subprocess.run(["git", "-C", str(root), "rev-parse", "--git-path", "hooks"],
                         capture_output=True, text=True)
    if out.returncode != 0:
        raise RuntimeError(f"{root} is not a git repository")
    p = Path(out.stdout.strip())
    return p if p.is_absolute() else root / p


def script() -> str:
    return f"#!/bin/sh\n{MARK}\nexec {launcher_command('hook', AGENT, 'run')} \"$@\"\n"


def install(root: Path, force: bool = False) -> Path:
    d = hooks_dir(root)
    d.mkdir(parents=True, exist_ok=True)
    path = d / "pre-commit"
    if path.exists() and MARK not in path.read_text(errors="replace") and not force:
        alt = d / "pre-commit.vernacular"
        alt.write_text(script())
        alt.chmod(alt.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        raise FileExistsError(f"{path} already exists and is not ours; wrote {alt} instead. "
                              f"Call it from your hook, or rerun with --force to replace yours.")
    path.write_text(script())
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def uninstall(root: Path) -> Path | None:
    try:
        path = hooks_dir(root) / "pre-commit"
    except RuntimeError:
        return None
    if path.exists() and MARK in path.read_text(errors="replace"):
        path.unlink()
        return path
    return None


def run() -> int:
    proj = Project.find(os.getcwd())
    if not proj.initialized or not proj.config["gate"].get("enabled", True):
        return 0
    sha = proj.head_sha()
    if not sha:
        return 0   # first commit: nothing existing to duplicate
    msg, gate = proj.turn_gate_check(AGENT, sha[:16])
    if not msg:
        return 0
    n, cap = gate.n_rejections, gate.max_rejections
    sys.stderr.write(f"vernacular pre-commit: commit blocked ({n}/{cap}; attempt {cap + 1} on this commit "
                     f"goes through; `git commit --no-verify` skips the check)\n\n{msg}\n")
    return 1
