"""Behavior diff core: replay old vs new over a corpus, diff, classify, flag.

The two versions come from git refs of one repo (checked out as detached
worktrees) or from two plain files. Each side runs in its own subprocess with
seeded randomness and per-call timeouts, so global state and module-level
caches cannot leak between versions.
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from vernacular.behavior.corpus import CorpusItem

RUNNER = Path(__file__).with_name("_runner.py")


# ---------------------------------------------------------------------------
# Value decoding / comparison
# ---------------------------------------------------------------------------

def decode(value: Any) -> Any:
    """Inverse of _runner.encode (Decimal/tuple/set/dict wrappers)."""
    if isinstance(value, dict) and "__type__" in value:
        kind = value["__type__"]
        if kind == "Decimal":
            return Decimal(value["value"])
        if kind == "float":
            return {"nan": float("nan"), "inf": float("inf"),
                    "-inf": float("-inf")}[value["value"]]
        if kind == "list":
            return [decode(v) for v in value["value"]]
        if kind == "tuple":
            return tuple(decode(v) for v in value["value"])
        if kind == "set":
            return {decode(v) for v in value["value"]}
        if kind == "dict":
            return {decode(k): decode(v) for k, v in value["value"]}
        if kind == "repr":
            return _Repr(value.get("class", "?"), value["value"])
    return value


class _Repr:
    """An output we could only capture as repr; compares by that repr."""

    def __init__(self, cls: str, text: str):
        self.cls, self.text = cls, text

    def __eq__(self, other):
        return isinstance(other, _Repr) and (self.cls, self.text) == (other.cls, other.text)

    def __hash__(self):
        return hash((self.cls, self.text))

    def __repr__(self):
        return self.text


def as_decimal(value: Any) -> Decimal | None:
    """Numeric value as Decimal (money-safe), or None. Bools are not numbers."""
    if isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value
    if isinstance(value, (int, float)):
        try:
            return Decimal(str(value))
        except InvalidOperation:
            return None
    return None


def values_changed(a: Any, b: Any, tolerance: Decimal = Decimal("0")) -> bool:
    da, db = as_decimal(a), as_decimal(b)
    if da is not None and db is not None:
        return abs(db - da) > tolerance
    if isinstance(a, float) and isinstance(b, float) and a != a and b != b:
        return False
    return a != b


# ---------------------------------------------------------------------------
# Replay
# ---------------------------------------------------------------------------

@dataclass
class Side:
    """One version to replay: a git ref of a repo, or a single file."""
    label: str
    repo: str | None = None
    ref: str | None = None
    file: str | None = None


def _git(repo: str, *args: str) -> str:
    proc = subprocess.run(["git", "-C", repo, *args],
                          capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout


def _checkout(side: Side, tmp: Path) -> Path:
    """Materialize a side; returns the directory to put on sys.path."""
    if side.file:
        src = Path(side.file)
        dest = tmp / side.label
        dest.mkdir()
        (dest / src.name).write_text(src.read_text())
        return dest
    dest = tmp / side.label
    _git(side.repo, "worktree", "add", "--detach", "--quiet", str(dest), side.ref)
    return dest


def _run_side(side: Side, root: Path, module: str, function: str,
              items: list[CorpusItem], seed: int, per_call_timeout: float,
              overall_timeout: float) -> list[dict]:
    job = {
        "sys_path": [str(root)],
        "module": module,
        "function": function,
        "seed": seed,
        "per_call_timeout": per_call_timeout,
        "items": [{"args": it.args, "kwargs": it.kwargs} for it in items],
    }
    try:
        proc = subprocess.run([sys.executable, str(RUNNER)], input=json.dumps(job),
                              capture_output=True, text=True,
                              timeout=overall_timeout)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"{side.label} replay exceeded {overall_timeout}s overall")
    if proc.returncode != 0:
        raise RuntimeError(f"{side.label} runner crashed: {proc.stderr.strip()[:500]}")
    payload = json.loads(proc.stdout)
    if "fatal" in payload:
        raise RuntimeError(f"{side.label}: cannot load {module}:{function}: {payload['fatal']}")
    return payload["results"]


# ---------------------------------------------------------------------------
# Diff
# ---------------------------------------------------------------------------

@dataclass
class Row:
    index: int
    group: str | None
    label: str | None
    input: Any
    status: str                    # unchanged | changed | error-change
    base: Any = None
    head: Any = None
    delta: Decimal | None = None   # head - base for numeric outputs
    base_error: str | None = None
    head_error: str | None = None
    flags: list[str] = field(default_factory=list)

    @property
    def flagged(self) -> bool:
        return bool(self.flags)


@dataclass
class BehaviorDiff:
    function: str
    base_label: str
    head_label: str
    rows: list[Row]
    expect_groups: list[str] = field(default_factory=list)

    @property
    def n(self) -> int:
        return len(self.rows)

    @property
    def changed(self) -> list[Row]:
        return [r for r in self.rows if r.status != "unchanged"]

    @property
    def flagged(self) -> list[Row]:
        return [r for r in self.rows if r.flagged]

    def stats(self) -> dict:
        deltas = [r.delta for r in self.changed if r.delta is not None]
        groups: dict[str, dict] = {}
        by_group: dict[str, list[Row]] = defaultdict(list)
        for r in self.rows:
            by_group[r.group or "(ungrouped)"].append(r)
        for name in sorted(by_group):
            rows = by_group[name]
            ch = [r for r in rows if r.status != "unchanged"]
            gd = [r.delta for r in ch if r.delta is not None]
            groups[name] = {
                "replayed": len(rows),
                "changed": len(ch),
                "pct_changed": round(100 * len(ch) / len(rows), 2) if rows else 0.0,
                "avg_delta": str(sum(gd) / len(gd)) if gd else None,
                "max_abs_delta": str(max(abs(d) for d in gd)) if gd else None,
            }
        return {
            "function": self.function,
            "base": self.base_label,
            "head": self.head_label,
            "replayed": self.n,
            "changed": len(self.changed),
            "unchanged": self.n - len(self.changed),
            "pct_changed": round(100 * len(self.changed) / self.n, 2) if self.n else 0.0,
            "error_changes": sum(1 for r in self.rows if r.status == "error-change"),
            "flagged": len(self.flagged),
            "avg_delta": str(sum(deltas) / len(deltas)) if deltas else None,
            "max_abs_delta": str(max(abs(d) for d in deltas)) if deltas else None,
            "expect_groups": self.expect_groups,
            "groups": groups,
        }


def _classify(items: list[CorpusItem], base_res: list[dict], head_res: list[dict],
              tolerance: Decimal, flag_delta: Decimal,
              expect_groups: list[str]) -> list[Row]:
    rows = []
    for i, (item, b, h) in enumerate(zip(items, base_res, head_res)):
        row = Row(index=i, group=item.group, label=item.label,
                  input=item.args[0] if len(item.args) == 1 and not item.kwargs
                  else {"args": item.args, "kwargs": item.kwargs},
                  status="unchanged")
        b_ok, h_ok = b["status"] == "ok", h["status"] == "ok"
        if not b_ok or not h_ok:
            row.base_error = b.get("error") if not b_ok else None
            row.head_error = h.get("error") if not h_ok else None
            row.base = decode(b["value"]) if b_ok else None
            row.head = decode(h["value"]) if h_ok else None
            same_error = (not b_ok and not h_ok
                          and b.get("error_type") == h.get("error_type")
                          and b["status"] == h["status"])
            if not same_error:
                row.status = "error-change"
                row.flags.append("error behavior changed")
            rows.append(row)
            continue
        row.base, row.head = decode(b["value"]), decode(h["value"])
        if values_changed(row.base, row.head, tolerance):
            row.status = "changed"
            db, dh = as_decimal(row.base), as_decimal(row.head)
            if db is not None and dh is not None:
                row.delta = dh - db
                if db != 0 and dh != 0 and (db > 0) != (dh > 0):
                    row.flags.append("sign flip")
                if abs(row.delta) >= flag_delta:
                    row.flags.append(f"large delta ({row.delta:+})")
            if expect_groups and (item.group or "(ungrouped)") not in expect_groups:
                row.flags.append(f"changed outside expected group(s) "
                                 f"{', '.join(expect_groups)}")
        rows.append(row)
    return rows


def behavior_diff(base: Side, head: Side, module: str, function: str,
                  items: list[CorpusItem], *, seed: int = 0,
                  per_call_timeout: float = 2.0, overall_timeout: float = 600.0,
                  tolerance: Decimal = Decimal("0"),
                  flag_delta: Decimal = Decimal("5"),
                  expect_groups: list[str] | None = None) -> BehaviorDiff:
    """Replay both versions over the corpus and diff the outputs."""
    if not items:
        raise ValueError("empty corpus")
    with tempfile.TemporaryDirectory(prefix="vernacular-behavior-") as td:
        tmp = Path(td)
        roots = {}
        try:
            for side in (base, head):
                roots[side.label] = _checkout(side, tmp)
            results = {}
            for side in (base, head):
                mod = Path(side.file).stem if side.file else module
                results[side.label] = _run_side(
                    side, roots[side.label], mod, function, items,
                    seed, per_call_timeout, overall_timeout)
        finally:
            for side in (base, head):
                if side.repo and side.label in roots:
                    subprocess.run(["git", "-C", side.repo, "worktree", "remove",
                                    "--force", str(roots[side.label])],
                                   capture_output=True)
    rows = _classify(items, results[base.label], results[head.label],
                     tolerance, flag_delta, expect_groups or [])
    return BehaviorDiff(function=f"{module}:{function}",
                        base_label=base.ref or base.file or base.label,
                        head_label=head.ref or head.file or head.label,
                        rows=rows, expect_groups=expect_groups or [])
