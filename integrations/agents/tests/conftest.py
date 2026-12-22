"""Shared fixtures: a small git repo with an existing helper, and runners for the CLI and hooks.

Everything is offline and model-free: the "agent" is the test writing files, and hooks are run the
way the agent would run them (the installed command line, JSON on stdin)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

AGENTS_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(AGENTS_DIR))
LAUNCHER = AGENTS_DIR / "vernacular_cli.py"

GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}

DUPLICATE = textwrap.dedent('''
    def average(values):
        total = 0.0
        for v in values:
            total += v
        return total / len(values)

    def report(values):
        return {"mean": average(values), "n": len(values)}
''')
FIXED = textwrap.dedent('''
    from pkg.stats import mean_of

    def report(values):
        return {"mean": mean_of(values), "n": len(values)}
''')
NEW_CODE = "def scaled(values, k):\n    return [k * v for v in values]\n"


def env(**extra) -> dict:
    e = {**os.environ, **GIT_ENV, "VERNACULAR_PROBE_PYTHON": sys.executable}
    e.pop("CLAUDE_PROJECT_DIR", None)
    e.update(extra)
    return e


def git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, env=env(), check=check)


def make_repo(base: Path, layout: str = "flat") -> Path:
    repo = base / "repo"
    pkg = repo / ("src/pkg" if layout == "src" else "pkg")
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("")
    (pkg / "stats.py").write_text(textwrap.dedent('''
        def mean_of(xs):
            """Arithmetic mean of a non-empty sequence of numbers."""
            return sum(xs) / len(xs)
    '''))
    (repo / "README.md").write_text("demo\n")
    git(repo, "init", "-q")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "init")
    return repo


@pytest.fixture
def repo(tmp_path) -> Path:
    return make_repo(tmp_path)


def cli(repo: Path, *args: str, check: bool = False) -> subprocess.CompletedProcess:
    p = subprocess.run([sys.executable, str(LAUNCHER), *args], cwd=repo, capture_output=True, text=True,
                       env=env(), timeout=300)
    if check and p.returncode != 0:
        raise AssertionError(f"{args}: rc={p.returncode}\n{p.stdout}\n{p.stderr}")
    return p


def init(repo: Path, *agents: str) -> subprocess.CompletedProcess:
    args = ["init", "--probe-python", sys.executable]
    for a in agents:
        args += ["--agent", a]
    return cli(repo, *args, check=True)


def run_command(command: str, payload: dict | None, cwd: Path, **extra_env) -> subprocess.CompletedProcess:
    """Run an installed hook command exactly as the agent would: via the shell, JSON on stdin."""
    return subprocess.run(command, shell=True, cwd=cwd, input=json.dumps(payload) if payload is not None else "",
                          capture_output=True, text=True, env=env(**extra_env), timeout=300)


def out_json(p: subprocess.CompletedProcess) -> dict:
    return json.loads(p.stdout) if p.stdout.strip() else {}
