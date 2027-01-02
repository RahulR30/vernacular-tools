"""Behavior diff core: replay old vs new over a corpus, diff, classify, flag.

The two versions come from git refs of one repo or from two plain files. Each side
runs in its own subprocess with seeded randomness, per-call timeouts and a short
list of environment variables. Head runs after base's files are deleted.

Each side is replayed several times with a different hash seed, every second time
in reverse order. A row whose result is not reproducible is never "unchanged".
"""
from __future__ import annotations

import json
import os
import signal
import site
import subprocess
import sys
import tempfile
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any, NamedTuple

from vernacular.behavior.changes import Module, Reach, Statement, changed_statements
from vernacular.behavior.corpus import CorpusItem, json_default
from vernacular.behavior.expect import Expected

RUNNER = Path(__file__).with_name("_runner.py")
PASSED_ENV = ("PATH", "LANG", "LANGUAGE", "TZ", "TMPDIR", "TEMP", "TMP", "SYSTEMROOT", "PYTHONPATH",
              "VIRTUAL_ENV", "CONDA_PREFIX", "LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH")
LARGE_DELTA = Decimal("5")        # wording only: "large delta" or "numeric change"
MAX_ERROR_SHARE = Decimal("0.1")  # inputs that may raise the same error in both versions
UNGROUPED = "(ungrouped)"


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


def _object_classes(node: Any) -> set[str]:
    if isinstance(node, dict):
        own = {node["class"]} if node["__type__"] == "object" else set()
        return own | _object_classes(node.get("value"))
    return set().union(*map(_object_classes, node)) if isinstance(node, list) else set()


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


@dataclass
class Replay:
    """Every run of one side, with the code it loaded."""
    runs: list[list[dict]]
    lines: dict[str, set[tuple[int, bool]]]  # executed and if in a function, per changed file
    loaded: set[str]
    sources: dict[str, bytes]      # of the changed files, and of the loaded ones if any of those changed


def _git(repo: str, *args: str, **env: str) -> str:
    proc = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True,
                          env={**os.environ, **env})
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout.strip()


def _checkout(side: Side, dest: Path, module: str) -> None:
    dest.mkdir()
    if side.file:
        (dest / f"{module}.py").write_bytes(Path(side.file).read_bytes())
        return
    git = ["-c", "core.hooksPath=/dev/null", "--work-tree", str(dest),
           "--git-dir", _git(side.repo, "rev-parse", "--absolute-git-dir")]
    index = str(dest.with_name("index"))
    _git(str(dest), *git, "read-tree", side.commit, GIT_INDEX_FILE=index)
    _git(str(dest), *git, "checkout-index", "--all", GIT_INDEX_FILE=index)


def _environment(home: Path, replay: int, extra: list[str]) -> dict[str, str]:
    kept = {k: v for k, v in os.environ.items()
            if k.upper() in PASSED_ENV or k.startswith("LC_") or k in extra}
    return {"HOME": str(home), "PYTHONUSERBASE": site.getuserbase(), **kept,
            "PYTHONHASHSEED": str(replay)}


def _kill_group(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (AttributeError, ProcessLookupError, PermissionError):  # Windows, or already gone
        proc.kill()


def _run_once(label: str, job: dict, root: Path, env: dict[str, str], timeout: float) -> dict:
    proc = subprocess.Popen([sys.executable, str(RUNNER)], cwd=root, env=env, text=True,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            start_new_session=True)
    try:
        out, err = proc.communicate(json.dumps(job, default=json_default), timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"{label} replay exceeded {timeout}s overall") from None
    finally:
        _kill_group(proc)
    try:
        payload = json.loads(out)
    except ValueError:
        raise RuntimeError(f"{label} runner crashed (exit {proc.returncode}): "
                           f"{err.strip()[-500:]}") from None
    if "fatal" in payload:
        hint = ("; if it is new in this change there is nothing to compare it with, and if it was "
                "renamed or moved, set base-function" if label == "base" else "")
        raise RuntimeError(f"{label}: cannot load {job['module']}:{job['function']}: "
                           f"{payload['fatal']}{hint}")
    if len(payload["results"]) != len(job["items"]):
        raise RuntimeError(f"{label} runner returned {len(payload['results'])} results "
                           f"for {len(job['items'])} inputs")
    return payload


def _replay(side: Side, target: str, items: list[CorpusItem], changed: list[str], *, seed: int,
            per_call_timeout: float, overall_timeout: float, path: list[str], replays: int,
            env: list[str]) -> Replay:
    module, _, function = target.partition(":")
    if side.file:
        module = module.rpartition(".")[2]
    with tempfile.TemporaryDirectory(prefix="vernacular-", ignore_cleanup_errors=True) as td:
        root, home = Path(td, "checkout"), Path(td, "home")
        home.mkdir()
        _checkout(side, root, module)
        job = {"root": str(root), "path": [*path, "."], "module": module, "function": function,
               "repo": _git(side.repo, "rev-parse", "--show-toplevel") if side.repo else None,
               "seed": seed, "per_call_timeout": per_call_timeout,
               "items": [{"args": it.args, "kwargs": it.kwargs} for it in items]}
        sources = {name: (root / name).read_bytes() for name in changed if (root / name).is_file()}
        payloads = [_run_once(side.label, {**job, "reverse": i % 2 == 1, "trace": [] if i else changed},
                              root, _environment(home, i, env), overall_timeout)
                    for i in range(replays)]
        loaded = set(payloads[0]["files"])
        if not loaded.isdisjoint(changed):
            sources |= {name: (root / name).read_bytes() for name in loaded if name not in sources}
    return Replay(runs=[p["results"] for p in payloads],
                  lines={name: set(map(tuple, lines)) for name, lines in payloads[0]["lines"].items()},
                  loaded=loaded, sources=sources)


# ---------------------------------------------------------------------------
# Diff
# ---------------------------------------------------------------------------

@dataclass
class Row:
    index: int
    group: str | None
    label: str | None
    input: Any
    status: str                    # unchanged | tolerated | same-error | changed | error-change | inconclusive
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
    expect: dict[str, Expected] = field(default_factory=dict)
    replays: int = 3
    flags: list[str] = field(default_factory=list)   # about the whole run, not one row
    notes: list[str] = field(default_factory=list)

    @property
    def changed(self) -> list[Row]:
        return [r for r in self.rows if r.status in ("changed", "error-change")]

    @property
    def flagged(self) -> list[Row]:
        return [r for r in self.rows if r.flagged]

    @property
    def needs_review(self) -> bool:
        return bool(self.flags or self.flagged)

    def stats(self) -> dict:
        def tally(rows: list[Row]) -> dict:
            status = Counter(r.status for r in rows)
            changed = status["changed"] + status["error-change"]
            deltas = [r.delta for r in rows if r.status == "changed" and r.delta is not None]
            return {
                "replayed": len(rows),
                "changed": changed,
                "unchanged": status["unchanged"],
                "tolerated": status["tolerated"],
                "same_error": status["same-error"],
                "inconclusive": status["inconclusive"],
                "pct_changed": round(100 * changed / len(rows), 2) if rows else 0.0,
                "avg_delta": str(sum(deltas) / len(deltas)) if deltas else None,
                "max_abs_delta": str(max(map(abs, deltas))) if deltas else None,
            }

        by_group: dict[str, list[Row]] = defaultdict(list)
        for r in self.rows:
            by_group[r.group or UNGROUPED].append(r)
        return {
            "function": self.function,
            "base": self.base_label,
            "head": self.head_label,
            "replays": self.replays,
            **tally(self.rows),
            "error_changes": sum(r.status == "error-change" for r in self.rows),
            "needs_review": self.needs_review,
            "run_flags": self.flags,
            "notes": self.notes,
            "flagged": len(self.flagged),
            "changed_not_flagged": sum(not r.flagged for r in self.changed),
            "flag_reasons": dict(Counter(f.split(":")[0] for r in self.rows
                                         for f in r.flags).most_common()),
            "expect_groups": self.expect_groups,
            "expect": {group: str(change) for group, change in self.expect.items()},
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


def _flag_number(c: Change, at: str, threshold: Decimal, tolerance: Decimal,
                 expected: Expected | None) -> list[tuple[str, str]]:
    found = []
    if c.base and c.head and (c.base > 0) != (c.head > 0):
        found.append(("sign flip", at))
    if expected:
        if not expected.matches(as_decimal(c.base), c.delta, tolerance):
            found.append(("not the expected change", f"{c.delta:+}{at}, expected {expected}"))
    elif abs(c.delta) >= threshold:
        found.append(("large delta" if abs(c.delta) >= LARGE_DELTA else "numeric change",
                      f"{c.delta:+}{at}"))
    return found


def _flag_changes(changes: list[Change], threshold: Decimal, tolerance: Decimal,
                  expected: Expected | None) -> list[str]:
    flags: dict[str, str] = {}
    for c in changes:
        at = f" at {c.path}" if c.path else ""
        found = {
            "number": lambda: _flag_number(c, at, threshold, tolerance, expected),
            "type": lambda: [("output type changed", f"{c.base!r} → {c.head!r}{at}")],
            "shape": lambda: [("output shape changed", at)],
            "form": lambda: [("same number, different form", f"{c.base} → {c.head}{at}")],
            "nonfinite": lambda: [("NaN or infinity", f"{c.base} → {c.head}{at}")],
            "value": lambda: [("non-numeric output changed", at)],
        }[c.kind]()
        for name, detail in found:
            flags.setdefault(name, f"{name}: {detail.strip()}" if detail else name)
    return list(flags.values())


def _classify(items: list[CorpusItem], base_runs: list[list[dict]], head_runs: list[list[dict]],
              tolerance: Decimal, threshold: Decimal, expect_groups: list[str],
              expect: dict[str, Expected], changed_classes: set[str]) -> list[Row]:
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

        group = item.group or UNGROUPED
        if (b["status"], b.get("error_type"), b.get("error")) != (
                h["status"], h.get("error_type"), h.get("error")):
            row.status = "error-change"
            row.flags.append("error behavior changed")
        elif b["status"] != "ok":
            row.status = "same-error"
        elif changes := compare(b["value"], h["value"], tolerance):
            real = [c for c in changes if c.kind != "tolerated"]
            row.status = "changed" if real else "tolerated"
            if real and not real[0].path:
                row.delta = real[0].delta
            row.flags += _flag_changes(real, threshold, tolerance, expect.get(group))

        for key, flag in (("args", "input mutated differently"),
                          ("printed", "printed output changed")):
            if _canon(b.get(key)) != _canon(h.get(key)):
                row.flags.append(flag)
                if row.status != "error-change":
                    row.status = "changed"
        if row.status in ("changed", "error-change") and expect_groups and group not in expect_groups:
            row.flags.insert(0, f"changed outside expected group(s): {', '.join(expect_groups)}")
        nodes = [r.get(key) for r in (b, h) for key in ("value", "args")]
        if stale := _object_classes(nodes) & changed_classes:
            row.flags.append(f"code of a returned class changed: {', '.join(sorted(stale))}")
            if row.status in ("unchanged", "tolerated"):
                row.status = "inconclusive"
    return rows


# ---------------------------------------------------------------------------
# What the run does not prove
# ---------------------------------------------------------------------------

def _plural(n: int, noun: str) -> str:
    return f"{n:,} {noun}{'' if n == 1 else 's'}"


def _unexecuted(module: Module, hits: set[tuple[int, bool]],
                statements: list[Statement]) -> dict[str, list[Statement]]:
    """Changed statements not seen to run, per owning name."""
    missed = defaultdict(list)
    for s in statements:
        ran = not s.shared and any((line, s.called) in hits for line in s.lines)
        if not ran and module.executable.intersection(s.lines):
            missed[min(s.owners, default="module level")].append(s)
    return missed


def _analyse(base: Replay, head: Replay, targets: tuple[str, str],
             changed: list[str]) -> tuple[list[str], list[str], set[str]]:
    """Run flags, notes, and the classes whose own code changed."""
    flags, notes, touched = [], [], set()
    sides, loaded = (base, head), base.loaded | head.loaded
    modules = [{name: Module(text) for name, text in side.sources.items() if name in loaded}
               for side in sides]
    reach = [Reach(parsed.values()) for parsed in modules]
    reachable = set().union(*(r.names({f, f.partition(".")[0]}) for r, f in zip(reach, targets)))
    empty = Module("")
    if apart := [name for name in changed if name not in loaded]:
        more = f" and {len(apart) - 3:,} more" if len(apart) > 3 else ""
        notes.append(f"{_plural(len(apart), 'changed file')} not loaded by this function, so not "
                     f"checked: {', '.join(apart[:3])}{more}")
    for name in filter(loaded.__contains__, changed):
        both = changed_statements(*(parsed.get(name, empty) for parsed in modules))
        touched |= {owner for statements in both for s in statements for owner in s.owners}
        removed, added = (_unexecuted(parsed[name], side.lines[name], statements)
                          if name in side.loaded else {}
                          for side, parsed, statements in zip(sides, modules, both))
        removed = {owner: unseen for owner, unseen in removed.items() if owner not in added}
        for missed, what in ((added, "changed"), (removed, "removed")):
            for owner, unseen in missed.items():
                unclear = any(s.shared for s in unseen)
                text = (f"{_plural(len(unseen), f'{what} statement')} in `{owner}` "
                        f"{'may not have run' if unclear else 'never ran'}, from "
                        f"{name}:{min(s.lines.start for s in unseen)}"
                        f"{' in base' if what == 'removed' else ''}"
                        f"{'. Code on the same line as its condition cannot be checked' if unclear else ''}")
                (flags if owner in reachable else notes).append(text)
    defined = {cls for r in reach for cls in r.bases}
    classes = {cls for cls in defined if any(r.class_behavior(cls) & touched for r in reach)}
    return flags, notes, classes


def _corpus_flags(rows: list[Row], runs: list[dict], expect_groups: list[str]) -> list[str]:
    flags = []
    groups = defaultdict(list)
    for r in rows:
        groups[r.group or UNGROUPED].append(r.status == "same-error")
    errors = sum(map(sum, groups.values()))
    uncovered = sorted(name for name, same in groups.items() if all(same))
    if errors > MAX_ERROR_SHARE * len(rows):
        flags.append(f"{errors:,} of {len(rows):,} inputs raise the same error in both versions, "
                     f"so they were not compared")
    elif uncovered:
        flags.append(f"Every input in {', '.join(uncovered)} raises, so no result was compared there")
    if all(r["status"] == "ok" and r["value"] is None and not {"args", "printed"} & r.keys()
           for r in runs):
        flags.append("Every input returns None and has no visible effect, so nothing was compared")
    if missing := [g for g in expect_groups if g not in groups]:
        flags.append(f"Expected group not in the corpus: {', '.join(missing)}")
    return flags


def behavior_diff(base: Side, head: Side, module: str, function: str,
                  items: list[CorpusItem], *, seed: int = 0,
                  per_call_timeout: float = 2.0, overall_timeout: float = 600.0,
                  tolerance: Decimal = Decimal("0"), flag_delta: Decimal = Decimal("0"),
                  expect_groups: list[str] | None = None,
                  expect: dict[str, Expected] | None = None, path: list[str] | None = None,
                  replays: int = 3, env: list[str] | None = None,
                  base_function: str | None = None) -> BehaviorDiff:
    """Replay both versions several times over the corpus and diff the outputs.

    expect states the change a group should make; any other change there is flagged.
    base_function is the old module:function when it was renamed or moved.
    """
    if not items:
        raise ValueError("empty corpus")
    if replays < 2:
        raise ValueError("replays must be at least 2")
    expect = expect or {}
    expect_groups = list(dict.fromkeys([*(expect_groups or []), *expect]))
    target = f"{module}:{function}"
    targets = (base_function or target, target)
    for side in (base, head):
        if side.repo:
            side.commit = _git(side.repo, "rev-parse", "--verify", "--end-of-options",
                               f"{side.ref}^{{commit}}")
    if base.repo and base.commit == head.commit:
        raise ValueError(f"base and head are the same commit ({base.commit[:10]})")
    if base.repo:
        names = _git(base.repo, "diff", "--name-only", "--no-renames", "-z", base.commit,
                     head.commit, "--", ":(top)*.py")
        changed = [name for name in names.split("\0") if name]
    else:
        changed = [f"{module.rpartition('.')[2]}.py"]

    old, new = (_replay(side, name, items, changed, seed=seed, per_call_timeout=per_call_timeout,
                        overall_timeout=overall_timeout, path=path or [], replays=replays,
                        env=env or [])
                for side, name in zip((base, head), targets))
    flags, notes, classes = _analyse(old, new, tuple(t.partition(":")[2] for t in targets), changed)
    seen = {cls for run in (old.runs[0], new.runs[0]) for r in run
            for cls in _object_classes([r.get("value"), r.get("args")])}
    rows = _classify(items, old.runs, new.runs, tolerance, flag_delta, expect_groups, expect,
                     {cls for cls in seen if cls.rpartition(".")[2] in classes})
    if all(r.status == "same-error" for r in rows):
        raise ValueError(f"every input raises the same error in both versions, so nothing was "
                         f"compared; check the corpus. First: {rows[0].base_error[:200]}")
    flags += _corpus_flags(rows, old.runs[0] + new.runs[0], expect_groups)
    still = [g for g in expect if g in {r.group for r in rows}
             and not any(r.group == g and r.status == "changed" for r in rows)]
    notes += [f"{g} was expected to change by {expect[g]}, but nothing changed there" for g in still]
    return BehaviorDiff(function=target, base_label=base.name, head_label=head.name, rows=rows,
                        expect_groups=expect_groups, expect=expect, replays=replays,
                        flags=flags, notes=notes)
