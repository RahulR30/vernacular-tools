"""Project state, snapshots, the Map and the Gate for a developer's own repository.

State lives in ``<repo>/.vernacular/`` (git-excluded, never uploaded anywhere)::

    config.json                  written by ``vernacular init``
    cache/gate_index.pkl         per-file Gate index, reused so a turn-start index costs ms, not s
    snapshots/head-<sha>/        .py files of a git commit (baseline for pre-commit / ``check``)
    sessions/<agent>-<id>/       session_snapshot/, turn/snapshot/, turn/gate.pkl (Gate state)
    latest_session               path of the newest session snapshot (``check --against session``)
    gate.jsonl                   local Gate log (every decision, for your own audit)
"""
from __future__ import annotations

import contextlib
import functools
import io
import json
import os
import pickle
import re
import shutil
import subprocess
import sys
import tarfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import VERN_ROOT  # noqa: F401  (puts the vernacular checkout on sys.path)

STATE_DIR = ".vernacular"
CONFIG_VERSION = 1
DEFAULT_CONFIG: dict[str, Any] = {
    "version": CONFIG_VERSION,
    "source_root": ".",          # directory holding the top-level packages ("src" for src layouts)
    "probe_python": None,        # interpreter the Gate runs probes with (the repo's own env)
    "agents": [],
    "map": {"enabled": True, "min_prompt_words": 4, "repo_budget": 1200, "k": 10},
    "gate": {"enabled": True, "max_rejections": 2, "budget_s": 50.0},
}
KEEP_SESSIONS = 8
RESOLVED = ("resolved_call", "resolved_removed", "resolved_rewritten", "justified")


class NotInitialized(RuntimeError):
    pass


# ----------------------------------------------------------------------------- helpers


def _git(root: Path, *args: str, check: bool = True) -> str | None:
    try:
        p = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if p.returncode != 0:
        if check:
            return None
        return None
    return p.stdout.strip()


def git_toplevel(start: Path) -> Path | None:
    out = _git(start, "rev-parse", "--show-toplevel")
    return Path(out).resolve() if out else None


def find_root(start: str | os.PathLike | None = None) -> Path:
    """Project root: the nearest ancestor with ``.vernacular/``, else the git top level, else start."""
    start = Path(start or os.getcwd()).resolve()
    for d in (start, *start.parents):
        if (d / STATE_DIR / "config.json").is_file():
            return d
    return git_toplevel(start) or start


def _deep_merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in (over or {}).items():
        out[k] = _deep_merge(base[k], v) if isinstance(v, dict) and isinstance(base.get(k), dict) else v
    return out


def detect_source_root(root: Path) -> str:
    """'.' if the repo root has a top-level package, 'src' for a src layout, else '.'."""
    def has_pkg(d: Path) -> bool:
        return d.is_dir() and any((c / "__init__.py").is_file() for c in d.iterdir()
                                  if c.is_dir() and not c.name.startswith("."))
    if has_pkg(root):
        return "."
    if has_pkg(root / "src"):
        return "src"
    return "."


def detect_probe_python(root: Path) -> str:
    """The repo's own interpreter (its virtualenv) if there is one, else the current one."""
    for cand in (root / ".venv" / "bin" / "python", root / "venv" / "bin" / "python",
                 root / ".venv" / "Scripts" / "python.exe", root / "venv" / "Scripts" / "python.exe"):
        if cand.exists():
            return str(cand)
    venv = os.environ.get("VIRTUAL_ENV")
    if venv and (Path(venv) / "bin" / "python").exists():
        return str(Path(venv) / "bin" / "python")
    return sys.executable


def _safe_id(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", s or "default")[:80]


# ----------------------------------------------------------------------------- project


@dataclass
class Project:
    root: Path

    @classmethod
    def find(cls, start: str | os.PathLike | None = None) -> "Project":
        return cls(find_root(start))

    # ---- config -------------------------------------------------------------------------
    @property
    def dir(self) -> Path:
        return self.root / STATE_DIR

    @property
    def config_path(self) -> Path:
        return self.dir / "config.json"

    @property
    def initialized(self) -> bool:
        return self.config_path.is_file()

    @functools.cached_property
    def config(self) -> dict:
        if not self.initialized:
            return _deep_merge(DEFAULT_CONFIG, {"source_root": detect_source_root(self.root)})
        return _deep_merge(DEFAULT_CONFIG, json.loads(self.config_path.read_text()))

    def save_config(self, cfg: dict) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        self.config_path.write_text(json.dumps(cfg, indent=2) + "\n")
        self.__dict__["config"] = _deep_merge(DEFAULT_CONFIG, cfg)
        self._exclude_from_git()

    def _exclude_from_git(self) -> None:
        """Keep .vernacular/ out of git without touching the tracked .gitignore."""
        info = _git(self.root, "rev-parse", "--git-path", "info/exclude")
        if not info:
            return
        p = Path(info) if Path(info).is_absolute() else self.root / info
        try:
            text = p.read_text() if p.exists() else ""
            if f"/{STATE_DIR}/" not in text.split():
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(text + ("" if text.endswith("\n") or not text else "\n") + f"/{STATE_DIR}/\n")
        except OSError:
            pass

    @property
    def workspace(self) -> Path:
        return (self.root / self.config.get("source_root", ".")).resolve()

    @property
    def probe_python(self) -> str:
        return self.config.get("probe_python") or detect_probe_python(self.root)

    @contextlib.contextmanager
    def scope(self):
        """Env the Gate/Map read: the probe interpreter; no RepoReuse 'self' modules."""
        keys = ("VERNACULAR_PROBE_PYTHON", "VERNACULAR_SELF_MODULES")
        saved = {k: os.environ.get(k) for k in keys}
        os.environ["VERNACULAR_PROBE_PYTHON"] = self.probe_python
        os.environ.pop("VERNACULAR_SELF_MODULES", None)
        try:
            yield
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    # ---- snapshots ----------------------------------------------------------------------
    def take_snapshot(self, dest: Path) -> Path:
        """Copy every importable .py file of the workspace to ``dest`` (atomically replaced)."""
        from vernacular.gate.hook import snapshot_workspace
        dest = Path(dest)
        tmp = dest.with_name(dest.name + f".tmp{os.getpid()}")
        snapshot_workspace(self.workspace, tmp)
        if dest.exists():
            old = dest.with_name(dest.name + f".old{os.getpid()}")
            dest.rename(old)
            tmp.rename(dest)
            shutil.rmtree(old, ignore_errors=True)
        else:
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp.rename(dest)
        return dest

    def head_sha(self) -> str | None:
        return _git(self.root, "rev-parse", "--verify", "-q", "HEAD")

    def head_snapshot(self) -> Path | None:
        """.py files of HEAD (under the source root), cached per commit. None without a commit."""
        sha = self.head_sha()
        if not sha:
            return None
        dest = self.dir / "snapshots" / f"head-{sha[:16]}"
        if dest.is_dir():
            return dest
        try:
            tar = subprocess.run(["git", "-C", str(self.root), "archive", "--format=tar", sha],
                                 capture_output=True, timeout=120, check=True).stdout
        except (OSError, subprocess.SubprocessError):
            return None
        from vernacular.gate.hook import SKIP_DIRS
        prefix = Path(os.path.relpath(self.workspace, self.root)).as_posix().strip(".").strip("/")
        tmp = dest.with_name(dest.name + f".tmp{os.getpid()}")
        with tarfile.open(fileobj=io.BytesIO(tar)) as tf:
            for m in tf.getmembers():
                if not (m.isfile() and m.name.endswith(".py")):
                    continue
                name = m.name
                if prefix:
                    if not name.startswith(prefix + "/"):
                        continue
                    name = name[len(prefix) + 1:]
                parts = name.split("/")
                if any(p in SKIP_DIRS or p.startswith(".") or not p.isidentifier() for p in parts[:-1]):
                    continue
                if not parts[-1][:-3].isidentifier():
                    continue
                out = tmp / name
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(tf.extractfile(m).read())
        tmp.mkdir(parents=True, exist_ok=True)
        olds = sorted((d for d in (self.dir / "snapshots").glob("head-*") if ".tmp" not in d.name),
                      key=lambda d: d.stat().st_mtime, reverse=True)
        for old in olds[2:]:   # keep the newest few commits
            shutil.rmtree(old, ignore_errors=True)
        tmp.rename(dest)
        return dest

    def session_dir(self, agent: str, session_id: str) -> Path:
        return self.dir / "sessions" / f"{_safe_id(agent)}-{_safe_id(session_id)}"

    def start_session(self, agent: str, session_id: str, fresh: bool = True) -> Path:
        """Session-start snapshot (kept on resume unless ``fresh``)."""
        sd = self.session_dir(agent, session_id)
        snap = sd / "session_snapshot"
        if fresh or not snap.is_dir():
            self.take_snapshot(snap)
        (self.dir / "latest_session").write_text(str(snap))
        self._prune_sessions(keep=sd)
        return snap

    def latest_session_snapshot(self) -> Path | None:
        p = self.dir / "latest_session"
        if p.is_file():
            snap = Path(p.read_text().strip())
            if snap.is_dir():
                return snap
        return None

    def _prune_sessions(self, keep: Path) -> None:
        root = self.dir / "sessions"
        dirs = sorted((d for d in root.iterdir() if d.is_dir()), key=lambda d: d.stat().st_mtime, reverse=True)
        for d in dirs[KEEP_SESSIONS:]:
            if d != keep:
                shutil.rmtree(d, ignore_errors=True)

    # ---- Map ----------------------------------------------------------------------------
    def map_text(self, task: str) -> tuple[str, dict]:
        from vernacular.map.adapter import build_map
        with self.scope():
            res = build_map(self.workspace, task, repo_budget=int(self.config["map"]["repo_budget"]))
        rec = res.record()
        rec.pop("index_errors", None)
        return res.text, rec

    def find_existing(self, query: str, k: int = 10) -> list[dict]:
        from vernacular.map.adapter import vmap_search
        with self.scope():
            hits = vmap_search(self.workspace, query, k=k)
        rel = os.path.relpath(self.workspace, self.root)
        return [{"qname": e.qname, "kind": e.kind, "signature": e.signature, "doc": e.doc,
                 "location": (Path(rel) / e.file).as_posix() + f":{e.line}" if rel != "." else e.location,
                 "score": round(float(s), 3)} for s, e in hits]

    # ---- Gate ---------------------------------------------------------------------------
    @property
    def index_cache_path(self) -> Path:
        return self.dir / "cache" / "gate_index.pkl"

    def index(self, snapshot: Path):
        """Gate index of ``snapshot``, reusing unchanged files from the on-disk cache."""
        from vernacular.gate.hook import index_workspace
        cached = None
        try:
            cached = pickle.loads(self.index_cache_path.read_bytes())
        except Exception:  # noqa: BLE001 - missing, stale or from another version: rebuild
            cached = None
        idx = index_workspace(snapshot, reuse=cached)
        if cached is None or set(idx.files) != set(cached.files) or any(
                cached.files.get(k, ("",))[0] != v[0] for k, v in idx.files.items()):
            self.index_cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.index_cache_path.with_suffix(f".tmp{os.getpid()}")
            idx._resolver = None
            tmp.write_bytes(pickle.dumps(idx))
            tmp.replace(self.index_cache_path)
        return idx

    def _detector(self):
        from vernacular.gate.hook import default_detector
        det = default_detector()
        budget = float(self.config["gate"].get("budget_s", 50.0))
        return functools.partial(det, budget_s=budget) if getattr(det, "__name__", "") == "detect" else det

    def new_gate(self, baseline: Path, meta: dict | None = None, max_rejections: int | None = None):
        from vernacular.gate.hook import Gate
        before = self.index(baseline)
        with self.scope():
            return Gate(snapshot_dir=baseline, workspace=self.workspace, log_path=self.dir / "gate.jsonl",
                        detect=self._detector(), meta=meta or {},
                        max_rejections=(int(self.config["gate"]["max_rejections"])
                                        if max_rejections is None else max_rejections),
                        before_index=before)

    def submit(self, gate) -> str | None:
        with self.scope():
            return gate.on_submit({"workspace": str(self.workspace)})

    def save_gate(self, gate, path: Path) -> None:
        det, gate.detect = gate.detect, None
        try:
            if gate.prev_after is not None:
                gate.prev_after._resolver = None
            gate.before._resolver = None
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(f".tmp{os.getpid()}")
            tmp.write_bytes(pickle.dumps(gate))
            tmp.replace(path)
        finally:
            gate.detect = det

    def load_gate(self, path: Path):
        try:
            gate = pickle.loads(Path(path).read_bytes())
        except Exception:  # noqa: BLE001
            return None
        gate.detect = self._detector()
        return gate

    # ---- per-turn Gate (agent hooks) ------------------------------------------------------
    def begin_turn(self, agent: str, session_id: str) -> Path:
        """Turn-start snapshot; resets the turn's Gate (rejection budget and findings)."""
        turn = self.session_dir(agent, session_id) / "turn"
        (turn / "gate.pkl").unlink(missing_ok=True)
        self.take_snapshot(turn / "snapshot")
        (turn / "turn.json").write_text(json.dumps({"started": time.time()}))
        return turn

    def turn_gate_check(self, agent: str, session_id: str, meta: dict | None = None) -> tuple[str | None, Any]:
        """Run the turn's Gate on the working tree. Returns (rejection message or None, gate).

        Baseline: the turn-start snapshot (one Gate per turn, as in gate/policy.md s1); if the
        prompt hook never ran, the session-start snapshot, then git HEAD. State (findings,
        rejections so far) is kept on disk between Stop calls, so the 2-rejection cap holds even
        though every hook call is a new process."""
        sd = self.session_dir(agent, session_id)
        turn = sd / "turn"
        state = turn / "gate.pkl"
        gate = self.load_gate(state) if state.is_file() else None
        if gate is None:
            baseline = next((p for p in (turn / "snapshot", sd / "session_snapshot") if p.is_dir()), None)
            baseline = baseline or self.head_snapshot()
            if baseline is None:
                return None, None
            gate = self.new_gate(baseline, meta={"agent": agent, "session": session_id, **(meta or {})})
        msg = self.submit(gate)
        self.save_gate(gate, state)
        return msg, gate

    # ---- one-shot check (CLI check, MCP check_duplicates) ---------------------------------
    def resolve_baseline(self, against: str | None) -> tuple[Path | None, str]:
        against = against or "auto"
        if against == "auto":
            s = self.latest_session_snapshot()
            return (s, "session") if s else (self.head_snapshot(), "head")
        if against == "session":
            return self.latest_session_snapshot(), "session"
        if against == "head":
            return self.head_snapshot(), "head"
        p = Path(against)
        return (p if p.is_dir() else None), str(p)

    def check(self, against: str | None = None, paths: list[str] | None = None) -> dict:
        """Gate findings for the working tree vs a baseline, without any rejection budget."""
        from vernacular.gate.hook import _reason_ok  # same rule the Gate applies to keep notes
        t0 = time.time()
        baseline, label = self.resolve_baseline(against)
        if baseline is None:
            return {"baseline": label, "error": f"no baseline snapshot ({label}); run `vernacular snapshot` "
                    "or commit first", "duplicates": [], "message": None}
        gate = self.new_gate(baseline, meta={"agent": "check"}, max_rejections=1)
        msg = self.submit(gate)
        after_funcs = gate.prev_after.funcs if gate.prev_after else {}
        rel = os.path.relpath(self.workspace, self.root)

        def loc(relpath: str, line: int) -> str:
            return ((Path(rel) / relpath).as_posix() if rel != "." else relpath) + f":{line}"

        want = {Path(p).as_posix().lstrip("./") for p in (paths or [])}
        out = []
        for fi in gate.findings.values():
            gi, f_info = after_funcs.get(fi.g), gate.before.funcs.get(fi.f)
            g_loc = loc(gi.relpath, gi.lineno) if gi else None
            if want and not (g_loc and any(g_loc.split(":")[0] == w or g_loc.startswith(w.rstrip("/") + "/")
                                           for w in want)):
                continue
            justified = bool(gi and gi.keep_reason and _reason_ok(gi.keep_reason))
            agree = gate._agree_line(fi.evidence)
            out.append({"new": fi.g, "new_location": g_loc, "existing": fi.f,
                        "existing_location": loc(f_info.relpath, f_info.lineno) if f_info else None,
                        "existing_signature": f_info.signature if f_info else None,
                        "existing_doc": f_info.doc1 if f_info else "", "evidence": agree,
                        "method": fi.evidence.get("method"),
                        "justified": justified, "keep_reason": gi.keep_reason if gi else None,
                        "blocking": not justified and fi.status not in RESOLVED})
        ev = gate.last_event or {}
        return {"baseline": label, "baseline_dir": str(baseline), "duplicates": out,
                "message": msg if any(d["blocking"] for d in out) else None,
                "changed": (ev.get("diff") or {}), "detector": ev.get("detector"),
                "latency_s": round(time.time() - t0, 3)}


def read_stdin_json() -> dict:
    raw = sys.stdin.read()
    if not raw.strip():
        return {}
    data = json.loads(raw)
    return data if isinstance(data, dict) else {}
