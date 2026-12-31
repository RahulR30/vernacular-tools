"""Behavior diff core: replay old vs new over a corpus, diff, classify, flag.

The two versions come from git refs of one repo (checked out as detached
worktrees) or from two plain files. Each side runs in its own subprocess with
seeded randomness and per-call timeouts, so global state and module-level
caches cannot leak between versions.

Each side is replayed several times with a different hash seed, every second time
in reverse order. A row whose result is not reproducible is never "unchanged".
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any, NamedTuple

from vernacular.behavior.corpus import CorpusItem, json_default

RUNNER = Path(__file__).with_name("_runner.py")


# ---------------------------------------------------------------------------
# Encoded values: decoding for display, exact comparison
# ---------------------------------------------------------------------------

class _Repr:
    """A display-only stand-in for an output that has no JSON form."""

    def __init__(self, text: str):
        self.text = text

    def __repr__(self):
        return self.text


def decode(node: Any) -> Any:
    """Readable Python value for a _runner.encode node."""
    if not isinstance(node, dict):
        return node
    kind, value = node["__type__"], node.get("value")
    if kind == "Decimal":
        return Decimal(value)
    if kind == "int":
        return int(value, 16)
    if kind == "float":
        return float(value)
    if kind == "list":
        return [decode(v) for v in value]
    if kind == "numpy":
        return decode(value)
    if kind == "opaque":
        return _Repr(f"<{node['class']}>")
    if kind == "repr":
        return _Repr(value)
    if kind == "dict":
        return _Repr("{" + ", ".join(f"{decode(k)!r}: {decode(v)!r}" for k, v in value) + "}")
    name = node.get("class", kind)
    return _Repr(f"{name}({', '.join(repr(decode(v)) for v in value)})")


def _opaque_class(node: Any) -> str | None:
    if isinstance(node, dict):
        if node["__type__"] == "opaque":
            return node["class"]
        node = node.get("value")
    if isinstance(node, list):
        return next(filter(None, map(_opaque_class, node)), None)
    return None


def as_decimal(value: Any) -> Decimal | None:
    """Numeric value as Decimal (money-safe), or None. Bools are not numbers."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (Decimal, int)):
        return Decimal(value)
    if isinstance(value, float):
        return Decimal(repr(float(value)))
    return None


def _type(node: Any) -> tuple:
    if isinstance(node, dict):
        kind = node["__type__"]
        return (kind, None) if kind in ("int", "float") else (kind, node.get("class"))
    return type(node).__name__, None


def _canon(node: Any) -> str:
    return json.dumps(node, sort_keys=True)


class Change(NamedTuple):
    kind: str                      # number | form | nonfinite | tolerated | type | shape | value
    path: str
    base: Any
    head: Any
    delta: Decimal | None = None


def compare(b: Any, h: Any, tolerance: Decimal = Decimal("0"), path: str = "") -> list[Change]:
    """Every difference between two encoded values. Empty means identical, types included."""
    if _canon(b) == _canon(h):
        return []
    if _type(b) != _type(h):
        return [Change("type", path, decode(b), decode(h))]
    x, y = decode(b), decode(h)
    dx, dy = as_decimal(x), as_decimal(y)
    if dx is not None and dy is not None:
        if not (dx.is_finite() and dy.is_finite()):
            return [Change("nonfinite", path, x, y)]
        delta = dy - dx
        if abs(delta) <= tolerance and tolerance:
            return [Change("tolerated", path, x, y, delta)]
        return [Change("number" if delta else "form", path, x, y, delta)]
    if not isinstance(b, dict) or b["__type__"] in ("set", "frozenset", "repr"):
        return [Change("value", path, x, y)]
    if b.get("shape") != h.get("shape"):
        return [Change("shape", path, x, y)]
    if b["__type__"] == "numpy":
        return compare(b["value"], h["value"], tolerance, path)
    if b["__type__"] == "dict":
        kb, kh = ({_canon(k): (k, v) for k, v in n["value"]} for n in (b, h))
        if kb.keys() != kh.keys():
            return [Change("shape", path, x, y)]
        pairs = [(decode(k), v, kh[c][1]) for c, (k, v) in kb.items()]
    else:
        if len(b["value"]) != len(h["value"]):
            return [Change("shape", path, x, y)]
        pairs = [(i, v, w) for i, (v, w) in enumerate(zip(b["value"], h["value"]))]
    return [c for k, v, w in pairs for c in compare(v, w, tolerance, f"{path}[{k!r}]")]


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
    commit: str | None = None

    @property
    def name(self) -> str:
        if self.commit and not self.commit.startswith(self.ref):
            return f"{self.ref} ({self.commit[:10]})"
        return self.ref or self.file or self.label


def _git(repo: str, *args: str) -> str:
    proc = subprocess.run(["git", "-C", repo, *args],
                          capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout.strip()


def _checkout(side: Side, tmp: Path, module: str) -> Path:
    """Materialize a side; returns its root directory."""
    dest = tmp / side.label
    if side.file:
        dest.mkdir()
        (dest / f"{module}.py").write_bytes(Path(side.file).read_bytes())
    else:
        _git(side.repo, "worktree", "add", "--detach", "--quiet", str(dest), side.commit)
    return dest


def _run_side(side: Side, root: Path, module: str, function: str,
              items: list[CorpusItem], seed: int, per_call_timeout: float,
              overall_timeout: float, path: list[str], replay: int) -> list[dict]:
    job = json.dumps({
        "root": str(root),
        "repo": _git(side.repo, "rev-parse", "--show-toplevel") if side.repo else None,
        "path": path,
        "module": module,
        "function": function,
        "seed": seed,
        "per_call_timeout": per_call_timeout,
        "reverse": replay % 2 == 1,
        "items": [{"args": it.args, "kwargs": it.kwargs} for it in items],
    }, default=json_default)
    try:
        proc = subprocess.run([sys.executable, str(RUNNER)], input=job, cwd=root,
                              env={**os.environ, "PYTHONHASHSEED": str(replay)},
                              capture_output=True, text=True, timeout=overall_timeout)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"{side.label} replay exceeded {overall_timeout}s overall")
    try:
        payload = json.loads(proc.stdout)
    except ValueError:
        raise RuntimeError(f"{side.label} runner crashed (exit {proc.returncode}): "
                           f"{proc.stderr.strip()[-500:]}")
    if "fatal" in payload:
        raise RuntimeError(f"{side.label}: cannot load {module}:{function}: {payload['fatal']}")
    if len(payload["results"]) != len(items):
        raise RuntimeError(f"{side.label} runner returned {len(payload['results'])} results "
                           f"for {len(items)} inputs")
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
    status: str                    # unchanged | changed | error-change | inconclusive
    base: Any = None
    head: Any = None
    delta: Decimal | None = None   # head - base for numeric outputs
    base_error: str | None = None
    head_error: str | None = None
    tolerated: bool = False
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
    replays: int = 3

    @property
    def n(self) -> int:
        return len(self.rows)

    @property
    def changed(self) -> list[Row]:
        return [r for r in self.rows if r.status in ("changed", "error-change")]

    @property
    def inconclusive(self) -> list[Row]:
        return [r for r in self.rows if r.status == "inconclusive"]

    @property
    def flagged(self) -> list[Row]:
        return [r for r in self.rows if r.flagged]

    def stats(self) -> dict:
        def tally(rows: list[Row]) -> dict:
            changed = [r for r in rows if r.status in ("changed", "error-change")]
            deltas = [r.delta for r in changed if r.delta is not None]
            return {
                "replayed": len(rows),
                "changed": len(changed),
                "unchanged": sum(r.status == "unchanged" for r in rows),
                "inconclusive": sum(r.status == "inconclusive" for r in rows),
                "same_error": sum(r.status == "unchanged" and bool(r.base_error) for r in rows),
                "pct_changed": round(100 * len(changed) / len(rows), 2) if rows else 0.0,
                "avg_delta": str(sum(deltas) / len(deltas)) if deltas else None,
                "max_abs_delta": str(max(map(abs, deltas))) if deltas else None,
            }

        by_group: dict[str, list[Row]] = defaultdict(list)
        for r in self.rows:
            by_group[r.group or "(ungrouped)"].append(r)
        return {
            "function": self.function,
            "base": self.base_label,
            "head": self.head_label,
            "replays": self.replays,
            **tally(self.rows),
            "error_changes": sum(r.status == "error-change" for r in self.rows),
            "tolerated": sum(r.tolerated for r in self.rows),
            "flagged": len(self.flagged),
            "changed_not_flagged": sum(not r.flagged for r in self.changed),
            "flag_reasons": dict(Counter(f.split(":")[0] for r in self.rows
                                         for f in r.flags).most_common()),
            "expect_groups": self.expect_groups,
            "groups": {name: tally(by_group[name]) for name in sorted(by_group)},
        }


def _inconclusive(base: list[dict], head: list[dict]) -> str | None:
    """Why this row proves nothing, or None. Takes every replay of one input."""
    if all(r["status"] == "timeout" for r in base + head):
        return "timed out in both versions"
    for label, (first, *others) in (("base", base), ("head", head)):
        if any(_canon(r) != _canon(first) for r in others):
            return f"not reproducible: {label} gave a different result when replayed"
        for node in (first.get("value"), first.get("args")):
            if cls := _opaque_class(node):
                return f"output cannot be compared exactly: {label} returned {cls}"
    return None


DEFAULT_FLAG_DELTA = Decimal("5")


def _flag_changes(changes: list[Change], flag_delta: Decimal, expected: bool) -> list[str]:
    flags: dict[str, str] = {}
    for c in changes:
        at = f" at {c.path}" if c.path else ""
        found = []
        if c.kind == "number":
            if c.base and c.head and (c.base > 0) != (c.head > 0):
                found.append(("sign flip", at))
            if abs(c.delta) >= flag_delta:
                large = abs(c.delta) >= (flag_delta or DEFAULT_FLAG_DELTA)
                found.append(("large delta" if large else "numeric change",
                              f"{c.delta:+}{at}"))
        elif c.kind == "type":
            found.append(("output type changed", f"{c.base!r} → {c.head!r}{at}"))
        elif c.kind == "shape":
            found.append(("output shape changed", at))
        elif c.kind == "form":
            found.append(("same number, different form", f"{c.base} → {c.head}{at}"))
        elif c.kind == "nonfinite":
            found.append(("NaN or infinity", f"{c.base} → {c.head}{at}"))
        elif c.kind == "value" and not expected:
            found.append(("non-numeric output changed", at))
        for name, detail in found:
            flags.setdefault(name, f"{name}: {detail.strip()}" if detail else name)
    return list(flags.values())


def _classify(items: list[CorpusItem], base_runs: list[list[dict]], head_runs: list[list[dict]],
              tolerance: Decimal, flag_delta: Decimal,
              expect_groups: list[str]) -> list[Row]:
    rows = []
    for i, item in enumerate(items):
        base, head = [run[i] for run in base_runs], [run[i] for run in head_runs]
        b, h = base[0], head[0]
        row = Row(index=i, group=item.group, label=item.label,
                  input=item.args[0] if len(item.args) == 1 and not item.kwargs
                  else {"args": item.args, "kwargs": item.kwargs},
                  status="unchanged", base=decode(b.get("value")), head=decode(h.get("value")),
                  base_error=b.get("error"), head_error=h.get("error"))
        rows.append(row)
        if reason := _inconclusive(base, head):
            row.status = "inconclusive"
            row.flags.append(reason)
            continue

        expected = (item.group or "(ungrouped)") in expect_groups
        if (b["status"], b.get("error_type"), b.get("error")) != (
                h["status"], h.get("error_type"), h.get("error")):
            row.status = "error-change"
            row.flags.append("error behavior changed")
        elif b["status"] == "ok":
            changes = compare(b["value"], h["value"], tolerance)
            row.tolerated = any(c.kind == "tolerated" for c in changes)
            changes = [c for c in changes if c.kind != "tolerated"]
            if changes:
                row.status = "changed"
                if not changes[0].path:
                    row.delta = changes[0].delta
                row.flags += _flag_changes(changes, flag_delta, expected)

        for key, flag in (("args", "input mutated differently"),
                          ("printed", "printed output changed")):
            if _canon(b.get(key)) != _canon(h.get(key)):
                row.flags.append(flag)
                if row.status == "unchanged":
                    row.status = "changed"
        if row.status != "unchanged" and expect_groups and not expected:
            row.flags.append(f"changed outside expected group(s): {', '.join(expect_groups)}")
    return rows


def behavior_diff(base: Side, head: Side, module: str, function: str,
                  items: list[CorpusItem], *, seed: int = 0,
                  per_call_timeout: float = 2.0, overall_timeout: float = 600.0,
                  tolerance: Decimal = Decimal("0"),
                  flag_delta: Decimal | None = None,
                  expect_groups: list[str] | None = None,
                  path: list[str] | None = None, replays: int = 3) -> BehaviorDiff:
    """Replay both versions several times over the corpus and diff the outputs.

    flag_delta defaults to 5 with expect_groups, else 0: every numeric change is flagged.
    """
    if flag_delta is None:
        flag_delta = DEFAULT_FLAG_DELTA if expect_groups else Decimal("0")
    if not items:
        raise ValueError("empty corpus")
    if replays < 2:
        raise ValueError("replays must be at least 2")
    sides = (base, head)
    target = f"{module}:{function}"
    if base.file:
        module = module.rpartition(".")[2]
    for side in sides:
        if side.repo:
            side.commit = _git(side.repo, "rev-parse", "--verify", "--end-of-options",
                               f"{side.ref}^{{commit}}")
    if base.repo and base.commit == head.commit:
        raise ValueError(f"base and head are the same commit ({base.commit[:10]})")

    with tempfile.TemporaryDirectory(prefix="vernacular-behavior-") as td:
        roots = {}
        try:
            for side in sides:
                roots[side.label] = _checkout(side, Path(td), module)
            runs = {side.label: [] for side in sides}
            for replay in range(replays):
                for side in sides:
                    runs[side.label].append(_run_side(
                        side, roots[side.label], module, function, items, seed,
                        per_call_timeout, overall_timeout, [*(path or []), "."], replay))
        finally:
            for side in sides:
                if side.repo and side.label in roots:
                    subprocess.run(["git", "-C", side.repo, "worktree", "remove",
                                    "--force", str(roots[side.label])],
                                   capture_output=True)
    rows = _classify(items, runs[base.label], runs[head.label],
                     tolerance, flag_delta, expect_groups or [])
    if all(r.status == "unchanged" and r.base_error for r in rows):
        raise ValueError(f"every input raises the same error in both versions, so nothing was "
                         f"compared; check the corpus. First: {rows[0].base_error[:200]}")
    return BehaviorDiff(function=target, base_label=base.name,
                        head_label=head.name, rows=rows, expect_groups=expect_groups or [],
                        replays=replays)
