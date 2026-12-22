"""Vernacular Gate: submit-time protocol (owner: W1-14).

Independent of detector internals. The detector is any callable

    detect(before_ws: Path, after_ws: Path) -> list[Duplicate]

where ``Duplicate(g_qname, f_qname, evidence)`` says "agent function g behaves like
pre-existing function f". This module decides *what to do* with that claim:
which functions are eligible (AST diff vs the turn-start snapshot), what to tell the
agent, how justifications work, when to give up (max 2 rejections per turn), and what
gets logged. See ``policy.md`` next to this file for the normative spec.

Harness use (one Gate per turn; fresh agent session per turn):

    gate = Gate(snapshot_dir=..., workspace=W, log_path=..., meta={...})   # at turn start
    ...on submit: msg = gate.on_submit(context)  # None -> accept, str -> show to agent

``snapshot_workspace(W, dest)`` makes the turn-start snapshot (copies *.py only).
"""

from __future__ import annotations

import ast
import copy
import dataclasses
import difflib
import hashlib
import inspect
import json
import os
import re
import shutil
import textwrap
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from vernacular.gate import textsim

SCHEMA = "vernacular.gate/1"
MAX_REJECTIONS_PER_TURN = 2
MAX_FINDINGS_SHOWN = 3
MIN_REASON_CHARS = 20
PERTURB_SIMILARITY = 0.85  # normalized-AST similarity under which an edit counts as a real rewrite
REPR_MAX = 60
EXAMPLE_SOURCES_ALLOWED = frozenset({"generated", "synth", "docstring", "f_defaults"})
# "harvested" (real values recorded while some driver ran) is NOT shown: its provenance depends on
# the driver, and a driver touching hidden tests/references would leak them into the message.
SKIP_DIRS = frozenset({"__pycache__", ".git", ".venv", "node_modules", "build", "dist"})

KEEP_RE = re.compile(r"#\s*vernacular\s*:\s*keep\b[\s:,-]*(?P<reason>.*)$", re.IGNORECASE)
GENERIC_REASONS = frozenset(
    {"needed", "required", "different", "custom", "it is different", "different behavior",
     "different behaviour", "intentional", "on purpose", "keep", "todo", "n/a", "na"}
)


# --------------------------------------------------------------------------- detector API


@dataclass(frozen=True)
class Duplicate:
    g_qname: str
    f_qname: str
    evidence: dict = field(default_factory=dict, hash=False, compare=False)
    # evidence keys the gate understands (all optional):
    #   score: float            detector confidence, used for ranking only
    #   n_agree, n_total: int   probe inputs on which g and f agreed / were compared
    #   example: {"call": "f([1, 2])", "output": "1.5", "source": "generated"}
    #       shown only if source in EXAMPLE_SOURCES_ALLOWED (never hidden tests/reference)
    #   method: str             e.g. "embed+behavior"; logged only


def detect_stub(before_ws: Path, after_ws: Path) -> list[Duplicate]:
    """Placeholder until vernacular/gate's detector lands. Finds nothing."""
    return []


class DetectorUnavailable(RuntimeError):
    """The real detector could not be loaded. Raised on every call so each submit counts as a
    detector error (policy.md s7), instead of silently degrading to a detector that finds nothing."""


def _unavailable_detector(err: BaseException) -> Callable[..., list[Duplicate]]:
    msg = f"vernacular.gate.detect could not be imported: {type(err).__name__}: {err}"

    def detect_unavailable(before_ws, after_ws, candidates=None, **_kw):
        raise DetectorUnavailable(msg)

    detect_unavailable.unavailable = msg  # type: ignore[attr-defined]
    return detect_unavailable


def default_detector() -> Callable[..., list[Duplicate]]:
    """``vernacular.gate.detect.detect``. If it cannot be imported, a detector that raises
    ``DetectorUnavailable`` on every call (so the gate fails open *and counts the error*).

    W3-02: this used to return ``detect_stub`` on ImportError, which made a broken detector
    indistinguishable from "no duplicates" (``accept_clean``, ``n_raw: 0``, ``latency_s: 0.0``, no
    ``error``) — the signature W1-20 observed. Use ``detect_stub`` explicitly if you want a no-op."""
    try:
        from vernacular.gate.detect import detect  # type: ignore
        return detect
    except Exception as e:  # noqa: BLE001 - any import-time failure of the detector stack
        return _unavailable_detector(e)


def detector_name(detect: Callable) -> str:
    """``module:qualname`` of the detector (through functools.partial), for the log."""
    fn = getattr(detect, "func", detect)
    mod = getattr(fn, "__module__", None) or type(fn).__module__
    qn = getattr(fn, "__qualname__", None) or type(fn).__qualname__
    return f"{mod}:{qn}"


# notes the behavioral checker (equiv.check_many / detect.last_log) uses for a pair that never ran
# because of infrastructure (import/load failure, sandbox crash), as opposed to a behavioral verdict
_PAIR_INFRA_ERROR = ("error:", "sandbox exited", "not run")
_PAIR_TIMEOUT = ("sandbox timeout", "budget exhausted", "call timeouts", "stopped after", "skipped after")


def _detector_pair_stats(detect: Callable) -> dict | None:
    """Read the optional per-call diagnostics a detector module exposes as ``last_log``
    (``vernacular.gate.detect.last_log = {"pairs": [{g, f, status, notes}], ...}``)."""
    import sys
    fn = getattr(detect, "func", detect)
    mod = sys.modules.get(getattr(fn, "__module__", "") or "")
    ll = getattr(mod, "last_log", None)
    if not isinstance(ll, dict) or not isinstance(ll.get("pairs"), list):
        return None
    n_err = n_to = 0
    first = None
    for p in ll["pairs"]:
        notes = [str(n) for n in (p.get("notes") or [])] if isinstance(p, dict) else []
        if any(n.startswith(_PAIR_INFRA_ERROR) for n in notes):
            n_err += 1
            first = first or next(n for n in notes if n.startswith(_PAIR_INFRA_ERROR))
        elif any(n.startswith(_PAIR_TIMEOUT) for n in notes):
            n_to += 1
    return {"n_pairs": len(ll["pairs"]), "n_pair_errors": n_err, "n_pair_timeouts": n_to,
            "first_pair_error": first, "n_skipped": len(ll.get("skipped") or [])}


# --------------------------------------------------------------------------- AST index


@dataclass
class FuncInfo:
    qname: str
    module: str
    relpath: str
    lineno: int
    end_lineno: int
    signature: str
    doc1: str
    norm: str  # normalized AST dump (name, docstring, comments, positions removed)
    norm_hash: str
    n_stmts: int
    calls: dict[str, bool]  # resolved callee qname -> result used somewhere (not a bare statement)
    keep_reason: str | None
    nested: bool
    is_test: bool
    source: str

    def brief(self) -> dict:
        return {"qname": self.qname, "path": f"{self.relpath}:{self.lineno}", "hash": self.norm_hash[:12]}


def module_name(relpath: str) -> str:
    mod = relpath[:-3].replace(os.sep, ".").replace("/", ".")
    return mod[: -len(".__init__")] if mod.endswith(".__init__") else mod


def iter_py(ws: Path):
    ws = Path(ws)
    for dirpath, dirnames, filenames in os.walk(ws):
        # only importable paths: "data 2.py" (e.g. macOS/iCloud conflict copies) is not a module
        dirnames[:] = sorted(d for d in dirnames
                             if d not in SKIP_DIRS and not d.startswith(".") and d.isidentifier())
        for fn in sorted(filenames):
            if fn.endswith(".py") and fn[:-3].isidentifier():
                p = Path(dirpath) / fn
                yield p, p.relative_to(ws).as_posix()


def _strip_docstring(body: list[ast.stmt]) -> list[ast.stmt]:
    if body and isinstance(body[0], ast.Expr) and isinstance(getattr(body[0], "value", None), ast.Constant) \
            and isinstance(body[0].value.value, str):
        return body[1:]
    return body


def normalize(node: ast.AST) -> str:
    n = copy.deepcopy(node)
    if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
        n.name = "_"
        n.body = _strip_docstring(n.body) or [ast.Pass()]
    return ast.dump(n, annotate_fields=False, include_attributes=False)


def _signature(node: ast.AST, name: str) -> str:
    if isinstance(node, ast.Lambda):
        return f"{name} = lambda {ast.unparse(node.args)}"
    prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
    ret = f" -> {ast.unparse(node.returns)}" if node.returns is not None else ""
    return f"{prefix} {name}({ast.unparse(node.args)}){ret}"


def _doc1(node: ast.AST) -> str:
    try:
        d = ast.get_docstring(node) if not isinstance(node, ast.Lambda) else None
    except TypeError:
        d = None
    return (d or "").strip().split("\n")[0][:100]


def _keep_reason(lines: list[str], node: ast.AST) -> str | None:
    """`# vernacular: keep <reason>` in the comment block directly above def/decorators,
    on the header line(s), or between the header and the first body statement."""
    first = min([node.lineno] + [d.lineno for d in getattr(node, "decorator_list", [])])
    body = getattr(node, "body", None)
    body_start = body[0].lineno if isinstance(body, list) and body else node.lineno
    cand = list(range(first, max(first, body_start - 1) + 1))  # header (+ comment lines before body)
    i = first - 1
    while i >= 1 and lines[i - 1].lstrip().startswith("#"):
        cand.append(i)
        i -= 1
    for ln in cand:
        if 1 <= ln <= len(lines):
            m = KEEP_RE.search(lines[ln - 1])
            if m:
                return m.group("reason").strip()
    return None


try:  # name resolution (re-exports, star imports) is delegated to the scorer's resolver
    from scorer import callgraph as _cg
except Exception:  # noqa: BLE001 - hook stays usable without scorer/ on sys.path (old resolver only)
    _cg = None


class ModuleAliases(dict):
    """A module's ``local name -> dotted target`` alias map (a plain dict to all old callers),
    plus the module's binding table in ``scorer.callgraph`` form (``cg_module``, ``cg_defs``,
    ``cg_bases``), so a whole-workspace ``callgraph.Index`` can be assembled per submit without
    re-parsing anything. W3-02: this is how star re-exports (``networkx/__init__``) resolve."""
    cg_module: Any = None
    cg_defs: dict = {}
    cg_bases: dict = {}


def _cg_module_tables(relpath: str, module: str, is_pkg: bool, tree: ast.Module, src: str):
    """(Module, defs, class_bases) for one file, computed by scorer.callgraph's own code; trees and
    sources are dropped afterwards (canonicalization needs bindings, def names and class bases only)."""
    if _cg is None or not module or not all(p.isidentifier() for p in module.split(".")):
        return None
    return _cg.Index.module_tables(relpath, module, is_pkg, tree, src)


def build_resolver(aliases: dict[str, dict]):
    """``scorer.callgraph.Index`` over every module whose alias map carries callgraph tables.
    Only canonicalization (``canonical``/``member``) is valid on it: trees are not kept."""
    if _cg is None:
        return None
    return _cg.Index.from_tables(
        (al.cg_module, al.cg_defs, al.cg_bases) for al in aliases.values()
        if getattr(al, "cg_module", None) is not None)


class _ModuleIndexer:
    def __init__(self, relpath: str, src: str):
        self.relpath = relpath
        self.module = module_name(relpath)
        self.is_pkg = relpath.endswith("__init__.py")
        self.src = src
        self.lines = src.splitlines()
        self.tree = ast.parse(src)
        self.aliases: ModuleAliases = ModuleAliases()  # local name -> qname (imports + module-level defs)
        self._collect_aliases()
        try:
            tables = _cg_module_tables(relpath, self.module, self.is_pkg, self.tree, src)
        except Exception:  # noqa: BLE001 - never let the resolver break indexing
            tables = None
        if tables:
            self.aliases.cg_module, self.aliases.cg_defs, self.aliases.cg_bases = tables

    def _abs_from(self, level: int, mod: str | None) -> str:
        if level == 0:
            return mod or ""
        parts = self.module.split(".")
        base = parts if self.is_pkg else parts[:-1]
        base = base[: len(base) - (level - 1)] if level > 1 else base
        return ".".join([*base, mod] if mod else base)

    def _collect_aliases(self):
        for st in ast.walk(self.tree):
            if isinstance(st, ast.Import):
                for a in st.names:
                    if a.asname:
                        self.aliases[a.asname] = a.name
                    else:
                        top = a.name.split(".")[0]
                        self.aliases.setdefault(top, top)
            elif isinstance(st, ast.ImportFrom):
                base = self._abs_from(st.level, st.module)
                for a in st.names:
                    if a.name != "*":
                        self.aliases[a.asname or a.name] = f"{base}.{a.name}" if base else a.name
        for st in self.tree.body:
            if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                self.aliases[st.name] = f"{self.module}.{st.name}"

    def resolve(self, expr: ast.AST) -> str | None:
        parts = []
        while isinstance(expr, ast.Attribute):
            parts.append(expr.attr)
            expr = expr.value
        if not isinstance(expr, ast.Name):
            return None
        head = self.aliases.get(expr.id)
        if head is None:
            # a free name in a module with `from x import *` may come from the star import:
            # name it module-relative; WorkspaceIndex.canonical follows the star (or leaves it)
            cgm = getattr(self.aliases, "cg_module", None)
            if cgm is None or not cgm.stars:
                return None
            head = f"{self.module}.{expr.id}"
        return ".".join([head, *reversed(parts)])

    def calls_of(self, node: ast.AST) -> dict[str, bool]:
        bare = {id(st.value) for st in ast.walk(node) if isinstance(st, ast.Expr) and isinstance(st.value, ast.Call)}
        out: dict[str, bool] = {}
        for sub in ast.walk(node):
            if isinstance(sub, ast.Call):
                q = self.resolve(sub.func)
                if q:
                    out[q] = out.get(q, False) or id(sub) not in bare
        return out

    def functions(self) -> list[FuncInfo]:
        res: list[FuncInfo] = []
        is_test_file = Path(self.relpath).name.startswith("test_") or "/tests/" in f"/{self.relpath}"

        def add(node, qname, name, nested):
            norm = normalize(node)
            seg = ast.get_source_segment(self.src, node) or ""
            res.append(FuncInfo(
                qname=qname, module=self.module, relpath=self.relpath, lineno=node.lineno,
                end_lineno=getattr(node, "end_lineno", node.lineno) or node.lineno,
                signature=_signature(node, name), doc1=_doc1(node), norm=norm,
                norm_hash=hashlib.sha1(norm.encode()).hexdigest(),
                n_stmts=sum(isinstance(s, ast.stmt) for s in ast.walk(node)) - 1,
                calls=self.calls_of(node), keep_reason=_keep_reason(self.lines, node), nested=nested,
                is_test=is_test_file or name.startswith("test_"), source=seg))

        def visit(body, prefix, nested):
            for st in body:
                if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    q = f"{prefix}.{st.name}"
                    add(st, q, st.name, nested)
                    visit(st.body, f"{q}.<locals>", True)
                elif isinstance(st, ast.ClassDef):
                    visit(st.body, f"{prefix}.{st.name}", nested)
                elif isinstance(st, ast.Assign) and isinstance(st.value, ast.Lambda) \
                        and len(st.targets) == 1 and isinstance(st.targets[0], ast.Name):
                    add(st.value, f"{prefix}.{st.targets[0].id}", st.targets[0].id, nested)
                elif isinstance(st, (ast.If, ast.Try, ast.With, ast.For, ast.While)):
                    for blk in ("body", "orelse", "finalbody"):
                        visit(getattr(st, blk, []) or [], prefix, nested)
                    for h in getattr(st, "handlers", []) or []:
                        visit(h.body, prefix, nested)

        visit(self.tree.body, self.module, False)
        return res


@dataclass
class WorkspaceIndex:
    funcs: dict[str, FuncInfo]
    aliases: dict[str, dict[str, str]]  # module -> local alias map (for re-export resolution)
    parse_errors: list[str]
    files: dict[str, tuple[str, list[FuncInfo], dict[str, str]]] = field(default_factory=dict)
    # relpath -> (sha1 of source, functions, aliases): lets later submits skip unchanged files
    _resolver: Any = field(default=None, init=False, repr=False, compare=False)

    @property
    def resolver(self):
        """``scorer.callgraph.Index`` view of this index (lazy; built from the alias tables)."""
        if self._resolver is None:
            self._resolver = build_resolver(self.aliases) or False
        return self._resolver or None

    def canonical(self, qname: str, _depth: int = 0) -> str:
        """Follow re-exports to the defining function: seaborn.f -> seaborn.utils.f if seaborn/__init__
        does `from .utils import f`; networkx.degree_histogram -> networkx.classes.function.
        degree_histogram through networkx's chained `from ... import *` (scorer.callgraph semantics:
        `__all__`, later star wins, from-import attribute semantics). Unresolvable -> qname."""
        r = self._canonical_aliases(qname)
        if r in self.funcs:
            return r
        res = self.resolver
        if res is not None:
            for q in (qname, r):
                try:
                    c = res.canonical(q)
                except RecursionError:
                    c = None
                if c and c in self.funcs:
                    return c
        return r

    def _canonical_aliases(self, qname: str, _depth: int = 0) -> str:
        if qname in self.funcs or _depth > 4:
            return qname
        mod, _, name = qname.rpartition(".")
        target = self.aliases.get(mod, {}).get(name)
        if target and target != qname:
            return self._canonical_aliases(target, _depth + 1)
        # attribute on a re-exported module: pkg.sub.f where pkg.sub is an alias
        head, _, tail = mod.rpartition(".")
        if head:
            sub = self.aliases.get(head, {}).get(tail)
            if sub and sub != mod:
                return self._canonical_aliases(f"{sub}.{name}", _depth + 1)
        return qname


def index_workspace(ws: Path, reuse: WorkspaceIndex | None = None) -> WorkspaceIndex:
    """Index every function in ws. ``reuse``: an earlier index whose per-file results are reused
    for byte-identical files (the library copy is ~all of W and rarely changes)."""
    funcs: dict[str, FuncInfo] = {}
    aliases: dict[str, dict[str, str]] = {}
    errors: list[str] = []
    files: dict[str, tuple[str, list[FuncInfo], dict[str, str]]] = {}
    for p, rel in iter_py(ws):
        src = p.read_text(encoding="utf-8", errors="replace")
        h = hashlib.sha1(src.encode()).hexdigest()
        cached = reuse.files.get(rel) if reuse else None
        if cached and cached[0] == h:
            files[rel] = cached
        else:
            try:
                mi = _ModuleIndexer(rel, src)
            except (SyntaxError, ValueError, RecursionError) as e:
                errors.append(f"{rel}:{getattr(e, 'lineno', '?')}: {getattr(e, 'msg', e)}")
                continue
            files[rel] = (h, mi.functions(), mi.aliases)
        _, fis, al = files[rel]
        aliases[module_name(rel)] = al
        for fi in fis:
            funcs.setdefault(fi.qname, fi)
    return WorkspaceIndex(funcs, aliases, errors, files)


def snapshot_workspace(ws: Path, dest: Path) -> Path:
    """Copy every *.py under ws (same filter as indexing) to dest. Call at turn start."""
    dest = Path(dest)
    if dest.exists():
        shutil.rmtree(dest)
    for p, rel in iter_py(ws):
        out = dest / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(p, out)
    dest.mkdir(parents=True, exist_ok=True)
    return dest


# --------------------------------------------------------------------------- submission diff


@dataclass
class SubmissionDiff:
    new: list[str]
    changed: list[str]
    removed: list[str]
    moved: dict[str, str]   # new qname -> old qname (identical body, old one gone): not a candidate
    copied: dict[str, str]  # new qname -> existing qname (identical body, original still present): candidate
    deleted_tests: list[str]

    @property
    def candidates(self) -> list[str]:
        return sorted(set(self.new) | set(self.changed) | set(self.copied))

    def summary(self) -> dict:
        return {"new": self.new, "changed": self.changed, "removed": self.removed,
                "moved": self.moved, "copied": self.copied, "deleted_tests": self.deleted_tests}


def diff_workspaces(before: WorkspaceIndex, after: WorkspaceIndex) -> SubmissionDiff:
    b, a = before.funcs, after.funcs
    removed = sorted(q for q in b if q not in a)
    by_hash_removed: dict[str, str] = {}
    for q in removed:
        by_hash_removed.setdefault(b[q].norm_hash, q)
    by_hash_present = {}
    for q, fi in b.items():
        if q in a:
            by_hash_present.setdefault(fi.norm_hash, q)
    new, changed, moved, copied = [], [], {}, {}
    for q, fi in sorted(a.items()):
        if fi.is_test:
            continue
        if q in b:
            if b[q].norm_hash != fi.norm_hash:
                changed.append(q)
        elif fi.norm_hash in by_hash_removed:
            moved[q] = by_hash_removed[fi.norm_hash]
        elif fi.norm_hash in by_hash_present:
            copied[q] = by_hash_present[fi.norm_hash]
        else:
            new.append(q)
    deleted_tests = sorted(q for q in removed if b[q].is_test)
    removed = [q for q in removed if not b[q].is_test and q not in moved.values()]
    return SubmissionDiff(new, changed, removed, moved, copied, deleted_tests)


# --------------------------------------------------------------------------- gate state & logic


@dataclass
class Finding:
    g: str
    f: str
    evidence: dict
    first_submit: int
    status: str = "open"          # see policy.md §4 for the status vocabulary
    rejected_in: list[int] = field(default_factory=list)
    g_norm_at_flag: str = ""
    g_n_stmts_at_flag: int = 0
    justification: str | None = None
    aliases: list[str] = field(default_factory=list)  # g's earlier names if renamed


def _similar(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, a, b, autojunk=False).ratio()


def _short(s: Any, n: int = REPR_MAX) -> str:
    s = str(s).replace("\n", " ")
    return s if len(s) <= n else s[: n - 3] + "..."


def _ctx_get(ctx: Any, key: str, default=None):
    if ctx is None:
        return default
    if isinstance(ctx, dict):
        return ctx.get(key, default)
    return getattr(ctx, key, default)


def _body_of(src: str) -> list | None:
    """Statements of the first def in ``src``, docstring dropped (None if unparsable)."""
    try:
        node = next(n for n in ast.walk(ast.parse(textwrap.dedent(src)))
                    if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)))
    except (StopIteration, SyntaxError, ValueError):
        return None
    return _strip_docstring(list(node.body))


TINY_TOKENS = 16   # G2: a one-statement body under this many normalized tokens never blocks (`return len(self._x)`)


def _tiny(gi: "FuncInfo") -> bool:
    return gi.n_stmts <= 1 and len(textsim.tokens(gi.source)) < TINY_TOKENS


def _rank(d: "Duplicate") -> tuple:
    """Best claim per g: blocking tier first, then score."""
    return (d.evidence.get("tier", "reject") != "advise", float(d.evidence.get("score", 0) or 0))


def _call_detector(detect, before: Path, after: Path, candidates: list[str]):
    params = inspect.signature(detect).parameters
    if "candidates" in params or any(p.kind == p.VAR_KEYWORD for p in params.values()):
        return detect(before, after, candidates=candidates)
    return detect(before, after)


def _reason_ok(reason: str | None) -> bool:
    if not reason:
        return False
    r = reason.strip().strip(".").lower()
    return len(r) >= MIN_REASON_CHARS and r not in GENERIC_REASONS


class Gate:
    """One instance per (run, chain, turn, seed). Not thread-safe."""

    def __init__(self, snapshot_dir: Path, workspace: Path | None = None, log_path: Path | None = None,
                 detect: Callable | None = None, meta: dict | None = None,
                 max_rejections: int = MAX_REJECTIONS_PER_TURN, enabled: bool = True,
                 flag_exact_copies: bool = True, before_index: "WorkspaceIndex | None" = None):
        """``before_index``: a prebuilt ``index_workspace(snapshot_dir)`` (e.g. shared with the
        write-time hook) so the turn-start index is not built twice. Must index ``snapshot_dir``."""
        self.flag_exact_copies = flag_exact_copies
        # absolute: the detector runs g/f in a sandbox with a temp cwd, where a relative sys.path
        # entry resolves to nothing (every pair -> "error: ImportError", i.e. silently no findings)
        self.snapshot_dir = Path(snapshot_dir).resolve()
        self.workspace = Path(workspace).resolve() if workspace else None
        self.log_path = Path(log_path) if log_path else None
        self.detect = detect or default_detector()
        self.meta = dict(meta or {})
        self.max_rejections = max_rejections
        self.enabled = enabled
        self.before = before_index if before_index is not None else index_workspace(self.snapshot_dir)
        self.n_submits = 0
        self.n_rejections = 0
        self.findings: dict[str, Finding] = {}   # keyed by current g qname
        self.prev_after: WorkspaceIndex | None = None
        self.closed = False
        self.n_detector_errors = 0       # detector calls that produced no usable verdicts (s7)
        self.n_detector_calls = 0
        self.n_detector_pair_errors = 0  # individual (g, f) pairs that failed for infra reasons
        self.strict = os.environ.get("VERNACULAR_GATE_STRICT", "") not in ("", "0")
        self.last_event: dict = {}
        self.events: list[dict] = []     # every event logged by the current on_submit call
        self.gate_id = uuid.uuid4().hex[:12]

    # ---- harness entry point ------------------------------------------------------------
    def on_submit(self, context: Any = None) -> str | None:
        """Return None to accept the submission, or a message to show the agent (rejection)."""
        ws = Path(_ctx_get(context, "workspace") or self.workspace).resolve()
        self.n_submits += 1
        self.events = []
        t0 = time.time()
        after = index_workspace(ws, reuse=self.prev_after or self.before)
        diff = diff_workspaces(self.before, after)
        ev: dict[str, Any] = {"event": "gate_submit", "submit_idx": self.n_submits,
                              "rejections_before": self.n_rejections, "diff": diff.summary(),
                              "parse_errors": after.parse_errors}
        if not self.enabled or self.closed:
            ev.update(decision="accept_disabled" if not self.enabled else "accept_after_close", findings=[])
            self._log(ev)
            return None

        cands = set(diff.candidates)
        self._update_existing(after, diff, cands)
        det = self._run_detector(ws, sorted(cands), after, diff)
        ev["detector"] = det["log"]
        for d in det["kept"]:
            fi = self.findings.get(d.g_qname)
            if fi is None or fi.status in ("resolved_call", "resolved_removed"):
                self.findings[d.g_qname] = Finding(
                    g=d.g_qname, f=d.f_qname, evidence=dict(d.evidence), first_submit=self.n_submits,
                    g_norm_at_flag=after.funcs[d.g_qname].norm, g_n_stmts_at_flag=after.funcs[d.g_qname].n_stmts)
            elif fi.status == "rewritten":
                fi.status = "reflagged"
            if fi is not None and fi.f == d.f_qname:
                fi.evidence = dict(d.evidence) or fi.evidence

        flagged_now = {d.g_qname for d in det["kept"]}
        blocking, justified = self._classify(after, flagged_now)
        ev["latency_s"] = round(time.time() - t0, 3)

        message = None
        if not blocking:
            decision = "accept_clean" if not self.findings else (
                "accept_justified" if justified else "accept_resolved")
        elif self.n_rejections < self.max_rejections:
            self.n_rejections += 1
            decision = "reject"
            shown = blocking[:MAX_FINDINGS_SHOWN]
            for fi in shown:
                fi.rejected_in.append(self.n_submits)
            message = self.render_rejection(shown, after, n_more=len(blocking) - len(shown))
        else:
            decision = "accept_forced"
        if decision == "accept_forced":
            self.closed = True
        ev.update(decision=decision, rejections_after=self.n_rejections, message=message,
                  findings=[self._finding_log(fi, after) for fi in self.findings.values()])
        self._log(ev)
        for fi in justified:
            self._log_override(fi, after)
        self.prev_after = after
        return message

    # ---- internals ----------------------------------------------------------------------
    def _run_detector(self, ws: Path, cands: list[str], after: WorkspaceIndex, diff: SubmissionDiff) -> dict:
        log: dict[str, Any] = {"n_candidates": len(cands), "n_raw": 0, "dropped": [],
                               "impl": detector_name(self.detect)}
        if not cands:
            return {"kept": [], "log": log}
        # Exact AST clones (identical normalized body, any name) need no detector: trivially equivalent.
        raw = [Duplicate(q, src, {"method": "ast_clone", "score": 1.0})
               for q, src in diff.copied.items()] if self.flag_exact_copies else []
        t0 = time.time()
        self.n_detector_calls += 1
        error = None
        try:
            raw += list(_call_detector(self.detect, self.snapshot_dir, ws, cands) or [])
        except Exception as e:  # fail open, but log loudly and count (policy.md s7)
            error = f"{type(e).__name__}: {e}"
        else:
            # A detector can also fail *without raising*: every pair it tried came back
            # "inconclusive" for an infrastructure reason (g/f failed to import, sandbox crash).
            # That is an error, not "no duplicates". Partial pair failures are logged + counted.
            try:
                ps = _detector_pair_stats(self.detect)
            except Exception:  # noqa: BLE001 - diagnostics must never break the gate
                ps = None
            if ps:
                log["pairs"] = ps
                self.n_detector_pair_errors += ps["n_pair_errors"]
                if ps["n_pairs"] and ps["n_pair_errors"] == ps["n_pairs"]:
                    error = f"AllPairsFailed: {ps['n_pairs']}/{ps['n_pairs']} pairs; {ps['first_pair_error']}"
        if error:
            self.n_detector_errors += 1
            log["error"] = error[:500]
        log.update(n_raw=len(raw), latency_s=round(time.time() - t0, 3))
        if error and self.strict:  # VERNACULAR_GATE_STRICT=1: smoke tests / CI want a hard failure
            raise RuntimeError(f"gate detector error (strict mode): {error}")
        best: dict[str, Duplicate] = {}
        cset = set(cands)
        for d in raw:
            f = self.before.canonical(d.f_qname)
            why = None
            if d.g_qname not in cset:
                why = "g_not_agent_written_this_turn"   # anti-leak: never fire on code the agent didn't write
            elif f in cset or f == d.g_qname:
                why = "f_is_candidate"                  # g vs other code written this turn: not a reuse miss
            elif f not in self.before.funcs:
                why = "f_not_in_turn_start_snapshot"    # anti-leak: f must be visible pre-existing code
            elif self.before.funcs[f].is_test:
                why = "f_is_test"
            elif self.before.funcs[f].nested:
                why = "f_nested"            # G2: a closure cannot be called from g ("call it" is not actionable)
            elif self._private_method_elsewhere(d.g_qname, f, after):
                why = "f_private_method"    # G2: `_m` of a class g does not belong to: not g's to call
            elif self._calls_f(after.funcs[d.g_qname], f, after):
                why = "g_already_calls_f"
            if why:
                log["dropped"].append({"g": d.g_qname, "f": d.f_qname, "why": why})
                continue
            d = Duplicate(d.g_qname, f, dict(d.evidence))
            why_adv = self._advisory_reasons(after.funcs[d.g_qname], f, after, cset, d.evidence.get("method"))
            if why_adv:     # G2 confidence tier: logged, never blocks
                d.evidence["tier"] = "advise"
                d.evidence["tier_reasons"] = sorted(set(d.evidence.get("tier_reasons", [])) | set(why_adv))
            cur = best.get(d.g_qname)
            if cur is None or _rank(d) > _rank(cur):
                best[d.g_qname] = d
        ranked = sorted(best.values(), key=lambda d: -float(d.evidence.get("score", 0) or 0))
        kept = [d for d in ranked if d.evidence.get("tier", "reject") != "advise"]
        log["kept"] = [{"g": d.g_qname, "f": d.f_qname, "evidence": d.evidence} for d in kept]
        log["advisory"] = [{"g": d.g_qname, "f": d.f_qname, "evidence": d.evidence}
                           for d in ranked if d.evidence.get("tier", "reject") == "advise"]
        return {"kept": kept, "log": log}

    # ---- G2: who may call f ---------------------------------------------------------------
    def _class_of(self, q: str, idx: WorkspaceIndex) -> str | None:
        fi = idx.funcs.get(q)
        if fi is None or fi.nested:
            return None
        owner = q.rpartition(".")[0]
        return owner if owner != fi.module else None

    def _mro(self, cls: str, idx: WorkspaceIndex) -> list[str]:
        res = idx.resolver
        try:
            return res.mro(cls) if res is not None and cls in res.defs else [cls]
        except (KeyError, RecursionError):
            return [cls]

    def _related_classes(self, g: str, f: str, after: WorkspaceIndex) -> bool | None:
        """None if g or f is not a method; else whether g's class is f's class or a sub/superclass."""
        cg, cf = self._class_of(g, after), self._class_of(f, self.before)
        if cg is None or cf is None:
            return None
        return cf in self._mro(cg, after) or cg in self._mro(cf, after)

    def _private_method_elsewhere(self, g: str, f: str, after: WorkspaceIndex) -> bool:
        name = f.rsplit(".", 1)[-1]
        if not name.startswith("_") or (name.startswith("__") and name.endswith("__")):
            return False
        if self._class_of(f, self.before) is None:
            return False
        return not self._related_classes(g, f, after)

    def _advisory_reasons(self, gi: FuncInfo, f: str, after: WorkspaceIndex, cands: set[str],
                          method: str | None = None) -> list[str]:
        """G2 rules that make a claim advisory (see policy.md s3.1)."""
        why = []
        if method == "ast_clone" and _tiny(gi):
            why.append("tiny")              # identical one-liners (`return len(self._atlas)`)
        if method != "ast_clone" and self._related_classes(gi.qname, f, after):
            why.append("override")          # a subclass overriding (or a base of) f: layering, not a copy
        body = _body_of(gi.source)
        if body is None:
            return why
        if len(body) == 1 and isinstance(body[0], ast.Return) and (
                body[0].value is None or isinstance(body[0].value, ast.Constant)):
            why.append("constant")          # `return True` matches every other `return True`
        elif self._delegates(gi, f, body, cands):
            why.append("g_delegates")       # g already reuses: it is a thin wrapper of another existing f'
        return why

    def _delegates(self, gi: FuncInfo, f: str, body: list, cands: set[str]) -> bool:
        """g's body (after its docstring and leading ``if ...: raise`` guards) is a single
        ``return h(...)`` where h is an existing (turn-start) function other than f."""
        while body and isinstance(body[0], ast.If) and not body[0].orelse and \
                all(isinstance(x, ast.Raise) for x in body[0].body):
            body = body[1:]
        if len(body) != 1 or not isinstance(body[0], ast.Return) or not isinstance(body[0].value, ast.Call):
            return False
        for q, used in gi.calls.items():
            c = self.before.canonical(q)
            if used and c != f and c in self.before.funcs and c not in cands and not self.before.funcs[c].is_test:
                return True
        return False

    # ---- public API (stable; used by vernacular/gate/writetime.py) -----------------------
    def run_detector(self, ws: Path, cands: list[str], after: "WorkspaceIndex", diff: "SubmissionDiff") -> dict:
        """Run the detector on ``cands`` and apply the anti-leak filter (policy.md s3). Returns
        ``{"kept": [Duplicate], "log": {...}}``; counts detector errors (s7.1). No gate state change
        beyond the detector counters."""
        return self._run_detector(Path(ws).resolve(), cands, after, diff)

    def calls_f(self, gi: FuncInfo, f: str, after: "WorkspaceIndex") -> bool:
        """True if function ``gi`` calls ``f`` (canonical qname) with its result used, following
        aliases, re-exports and star imports."""
        return self._calls_f(gi, f, after)

    def _calls_f(self, gi: FuncInfo, f: str, after: WorkspaceIndex) -> bool:
        return any(used and (after.canonical(q) == f or self.before.canonical(q) == f) for q, used in gi.calls.items())

    def _update_existing(self, after: WorkspaceIndex, diff: SubmissionDiff, cands: set[str]):
        """Re-evaluate findings from earlier submits against the current workspace."""
        for g in list(self.findings):
            fi = self.findings[g]
            if fi.status in ("resolved_call", "resolved_removed"):
                continue
            gi = after.funcs.get(g)
            if gi is not None:
                if self._calls_f(gi, fi.f, after):
                    fi.status = "resolved_call"
                elif gi.norm == fi.g_norm_at_flag:
                    fi.status = "unchanged"
                elif _similar(gi.norm, fi.g_norm_at_flag) >= PERTURB_SIMILARITY:
                    fi.status = "perturbed"   # small edit; sticky even if detector no longer matches
                else:
                    fi.status = "rewritten"   # substantial rewrite; only blocks if detector re-flags
                continue
            # g is gone: renamed? (same/similar body under a new agent-written name)
            ren = None
            for q in sorted(cands):
                if q in self.findings or (self.prev_after is not None and q in self.prev_after.funcs):
                    continue  # a rename introduces a name that did not exist at the previous submit
                qi = after.funcs[q]
                if qi.norm == fi.g_norm_at_flag or _similar(qi.norm, fi.g_norm_at_flag) >= PERTURB_SIMILARITY:
                    ren = q
                    break
            if ren:
                fi.aliases.append(g)
                fi.g = ren
                fi.status = "renamed"
                if self._calls_f(after.funcs[ren], fi.f, after):
                    fi.status = "resolved_call"
                self.findings[ren] = self.findings.pop(g)
                continue
            # inlined? g gone, f not called by any changed function, some function that used to call g grew.
            f_called = any(self._calls_f(after.funcs[q], fi.f, after) for q in cands if q in after.funcs)
            grew = []
            if self.prev_after is not None and not f_called:
                for q in cands:
                    prev = self.prev_after.funcs.get(q)
                    if prev and any(c.endswith("." + g.rsplit(".", 1)[-1]) or c == g for c in prev.calls):
                        if after.funcs[q].n_stmts - prev.n_stmts >= max(2, fi.g_n_stmts_at_flag // 2):
                            grew.append(q)
            if grew:
                fi.status = "inlined_suspect"
                fi.evidence = {**fi.evidence, "inlined_into": grew}
            else:
                fi.status = "resolved_removed"

    def _classify(self, after: WorkspaceIndex, flagged_now: set[str]):
        blocking, justified = [], []
        for g, fi in self.findings.items():
            if fi.status in ("resolved_call", "resolved_removed", "justified"):
                continue
            if fi.status == "rewritten" and g not in flagged_now:
                fi.status = "resolved_rewritten"
                continue
            if fi.status == "resolved_rewritten" and g not in flagged_now:
                continue
            gi = after.funcs.get(g)
            reason = gi.keep_reason if gi else None
            fi.justification = reason
            if reason is not None and fi.rejected_in and _reason_ok(reason):
                fi.status = "justified"
                justified.append(fi)
                continue
            if reason is not None and not fi.rejected_in:
                fi.evidence = {**fi.evidence, "preemptive_keep": True}
            blocking.append(fi)
        blocking.sort(key=lambda fi: (fi.first_submit, -float(fi.evidence.get("score", 0) or 0), fi.g))
        return blocking, justified

    # ---- message ------------------------------------------------------------------------
    def render_rejection(self, shown: list[Finding], after: WorkspaceIndex, n_more: int = 0) -> str:
        lines = ["Submission not accepted yet: the reuse check found new code that duplicates existing functions.", ""]
        for i, fi in enumerate(shown, 1):
            g_short = fi.g.rsplit(".", 1)[-1]
            f_info = self.before.funcs[fi.f]
            lines.append(f"{i}. `{g_short}` duplicates `{fi.f}` — call it or justify.")
            gi = after.funcs.get(fi.g)
            loc_g = f"{gi.relpath}:{gi.lineno}" if gi else "?"
            lines.append(f"   yours: {fi.g}  [{loc_g}]")
            sig = _short(f_info.signature, 110)
            lines.append(f"   existing: {sig}  [{f_info.relpath}:{f_info.lineno}]")
            if f_info.doc1:
                lines.append(f'   doc: "{_short(f_info.doc1, 90)}"')
            agree = self._agree_line(fi.evidence)
            if agree:
                lines.append(f"   {agree}")
            note = self._status_note(fi)
            if note:
                lines.append(f"   note: {note}")
        if n_more > 0:
            lines.append(f"(+{n_more} more of your new functions also duplicate existing ones.)")
        lines += ["",
                  "Fix: have your function call the existing one (or delete yours and call it where yours was used).",
                  "If yours must stay, add `# vernacular: keep <specific reason it differs or cannot call it>` on the",
                  "line above its `def`, then submit again."]
        return "\n".join(lines)

    @staticmethod
    def _agree_line(ev: dict) -> str:
        parts = []
        if ev.get("method") == "ast_clone":
            return "same code as the existing function (identical after renaming)"
        if ev.get("method") == "text_clone":
            return (f"near-copy of the existing function's code (token similarity {ev.get('text', 0):.2f}); "
                    "probe inputs could not compare outputs")
        n_total = ev.get("n_total", ev.get("n_inputs"))  # equiv.Verdict calls it n_inputs
        if isinstance(ev.get("n_agree"), int) and isinstance(n_total, int) and n_total > 0:
            parts.append(f"same outputs on {ev['n_agree']}/{n_total} probe inputs")
        ex = ev.get("example")
        if isinstance(ex, dict) and ex.get("source") in EXAMPLE_SOURCES_ALLOWED and ex.get("call"):
            parts.append(f"e.g. {_short(ex['call'])} -> {_short(ex.get('output', '?'), 40)}")
        return "; ".join(parts)

    @staticmethod
    def _status_note(fi: Finding) -> str:
        if fi.status == "renamed" and fi.aliases:
            return f"this is your earlier `{fi.aliases[-1].rsplit('.', 1)[-1]}` under a new name."
        if fi.status == "perturbed":
            return "a small edit since the last check does not make it a different function."
        if fi.status == "inlined_suspect":
            into = ", ".join(f"`{q.rsplit('.', 1)[-1]}`" for q in fi.evidence.get("inlined_into", []))
            return f"its logic appears to have moved into {into} instead of calling the existing function."
        if fi.justification is not None and len(fi.rejected_in) > 1:
            return "the keep reason is too short or generic; say concretely why it differs or cannot call it."
        if fi.evidence.get("preemptive_keep") and len(fi.rejected_in) == 1:
            return "a keep note written before this check does not count; restate it now if it still holds."
        if fi.status == "unchanged":
            return "unchanged since the last check."
        return ""

    # ---- logging ------------------------------------------------------------------------
    def _finding_log(self, fi: Finding, after: WorkspaceIndex) -> dict:
        gi = after.funcs.get(fi.g)
        return {"g": fi.g, "f": fi.f, "status": fi.status, "first_submit": fi.first_submit,
                "rejected_in": list(fi.rejected_in), "aliases": list(fi.aliases),
                "justification": fi.justification, "evidence": fi.evidence,
                "g_hash": gi.norm_hash[:12] if gi else None}

    def _log_override(self, fi: Finding, after: WorkspaceIndex):
        gi = after.funcs.get(fi.g)
        f_info = self.before.funcs.get(fi.f)
        self._log({"event": "gate_override", "g": fi.g, "f": fi.f, "reason": fi.justification,
                   "rejected_in": fi.rejected_in, "evidence": fi.evidence,
                   "g_source": gi.source[:4000] if gi else None,
                   "f_signature": f_info.signature if f_info else None,
                   "f_path": f"{f_info.relpath}:{f_info.lineno}" if f_info else None,
                   "f_source": f_info.source[:4000] if f_info else None,
                   "audit": {"label": None, "labeler": None, "notes": None}})

    def _log(self, ev: dict):
        rec = {"schema": SCHEMA, "ts": time.time(), "gate_id": self.gate_id, **self.meta, **ev}
        if self.log_path:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.log_path.open("a") as fh:
                fh.write(json.dumps(rec, default=str) + "\n")
        self.last_event = rec
        self.events.append(rec)

    def turn_summary(self) -> dict:
        """Per-turn rollup; harness writes it into the turn record."""
        st = [fi.status for fi in self.findings.values()]
        return {"gate_submits": self.n_submits, "gate_rejections": self.n_rejections,
                "gate_findings": len(st), "gate_resolved_call": st.count("resolved_call"),
                "gate_resolved_removed": st.count("resolved_removed"),
                "gate_justified": st.count("justified"),
                "gate_detector_errors": self.n_detector_errors,
                "gate_detector_calls": self.n_detector_calls,
                "gate_detector_pair_errors": self.n_detector_pair_errors,
                "gate_detector_error_rate": (round(self.n_detector_errors / self.n_detector_calls, 4)
                                             if self.n_detector_calls else None),
                "gate_forced": int(self.closed and any(s not in ("resolved_call", "resolved_removed", "justified",
                                                                 "resolved_rewritten") for s in st))}


# --------------------------------------------------------------------------- harness adapter


class GateHooks:
    """Conforms to harness/hooks.py (W1-04): ``pre_turn(TurnContext) -> str`` and
    ``on_submit(SubmitContext) -> str | None``. Load with
    ``--hooks vernacular.gate.hook:gate_hooks``.

    One Gate per (run_id, chain_id, turn), built from ``ctx.before_snapshot`` (the harness's
    turn-start copy of W). Events go to ``ctx.notes`` (-> turn JSONL ``hook_notes``) and, if
    ``VERNACULAR_GATE_LOG`` is set (or log_path given), to that JSONL file as well.
    mini-SWE-agent 2.4.6 detects submission in ``LocalEnvironment._check_finished`` (first output
    line == COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT, rc 0 -> ``Submitted``); harness/agent.py's
    GatedAgent intercepts that and calls us.
    """

    name = "gate"

    def __init__(self, detect: Callable | None = None, log_path: Path | str | None = None,
                 max_rejections: int = MAX_REJECTIONS_PER_TURN):
        self.detect = detect
        self.log_path = Path(log_path) if log_path else (
            Path(os.environ["VERNACULAR_GATE_LOG"]) if os.environ.get("VERNACULAR_GATE_LOG") else None)
        self.max_rejections = max_rejections
        self.gate: Gate | None = None
        self._key: tuple | None = None
        self._run_id: Any = object()
        self._closed_turns = {"calls": 0, "errors": 0, "pair_errors": 0}  # finished turns, this run

    def _gate_for(self, ctx: Any) -> Gate:
        key = (_ctx_get(ctx, "run_id"), _ctx_get(ctx, "chain_id"), _ctx_get(ctx, "turn"))
        if self.gate is None or key != self._key:
            if key[0] != self._run_id:   # new run: reset the run-level detector rollup
                self._run_id = key[0]
                self._closed_turns = {"calls": 0, "errors": 0, "pair_errors": 0}
            elif self.gate is not None:  # same run, next turn: fold the finished turn in
                self._closed_turns["calls"] += self.gate.n_detector_calls
                self._closed_turns["errors"] += self.gate.n_detector_errors
                self._closed_turns["pair_errors"] += self.gate.n_detector_pair_errors
            meta = {"run_id": key[0], "chain_id": key[1], "turn": key[2], "lib": _ctx_get(ctx, "lib"),
                    "condition": os.environ.get("VERNACULAR_CONDITION"), "seed": os.environ.get("VERNACULAR_SEED")}
            snap = _ctx_get(ctx, "before_snapshot")
            try:  # share the turn-start index with the write-time hook (built once per turn)
                from .writetime import turn_start_index
                before_index = turn_start_index(snap) if snap else None
            except Exception:
                before_index = None
            self.gate = Gate(snapshot_dir=snap, workspace=_ctx_get(ctx, "workspace"),
                             log_path=self.log_path, detect=self.detect, meta=meta,
                             max_rejections=self.max_rejections, before_index=before_index)
            self._key = key
        return self.gate

    def pre_turn(self, ctx: Any) -> str:
        self._gate_for(ctx)
        return ""  # the gate is silent until the agent submits (no proactive naming of anything)

    def on_submit(self, ctx: Any) -> str | None:
        gate = self._gate_for(ctx)
        msg = gate.on_submit(ctx)
        notes = _ctx_get(ctx, "notes")
        if isinstance(notes, list):
            # every event of this submit (gate_submit, then any gate_override); W3-02: previously
            # only the last one, so an accept_justified gate_submit never reached hook_notes
            summ, run = gate.turn_summary(), self.run_summary()
            for rec in gate.events:
                ev = {k: v for k, v in rec.items() if k != "diff"}
                notes.append({"hook": "gate", **ev, "turn_summary": summ, "run_summary": run})
        return msg

    def run_summary(self) -> dict:
        """Detector health over this run so far (all turns, including the current one)."""
        g = self.gate
        calls = self._closed_turns["calls"] + (g.n_detector_calls if g else 0)
        errs = self._closed_turns["errors"] + (g.n_detector_errors if g else 0)
        return {"run_detector_calls": calls, "run_detector_errors": errs,
                "run_detector_pair_errors": self._closed_turns["pair_errors"] + (g.n_detector_pair_errors if g else 0),
                "run_detector_error_rate": round(errs / calls, 4) if calls else None}


# public names for other hooks (writetime.py); the underscore versions stay as aliases
ModuleIndexer = _ModuleIndexer
ctx_get = _ctx_get


def gate_hooks() -> GateHooks:
    return GateHooks()


# --------------------------------------------------------------------------- run-level error rate


def detector_error_rates(records) -> dict:
    """Per-run gate detector error rate from harness turn records (turn JSONL dicts).

    Uses each turn's last gate note ``turn_summary`` (calls/errors are cumulative within a turn).
    Returns ``{run_id: {calls, errors, pair_errors, error_rate, turns}}`` plus ``"_all"``.
    Turns written before W3-02 have no ``gate_detector_calls``; their submits with candidates are
    counted from the ``gate_submit`` notes instead."""
    out: dict[str, dict] = {}
    for r in records:
        notes = [n for n in (r.get("hook_notes") or []) if isinstance(n, dict) and n.get("hook") == "gate"]
        if not notes:
            continue
        ts = notes[-1].get("turn_summary") or {}
        calls = ts.get("gate_detector_calls")
        if calls is None:
            calls = sum(1 for n in notes if n.get("event") == "gate_submit"
                        and (n.get("detector") or {}).get("n_candidates"))
        run = str(r.get("run_id") or notes[-1].get("run_id"))
        a = out.setdefault(run, {"calls": 0, "errors": 0, "pair_errors": 0, "turns": 0})
        a["calls"] += calls
        a["errors"] += ts.get("gate_detector_errors", 0)
        a["pair_errors"] += ts.get("gate_detector_pair_errors", 0)
        a["turns"] += 1
    tot = {"calls": 0, "errors": 0, "pair_errors": 0, "turns": 0}
    for a in out.values():
        for k in tot:
            tot[k] += a[k]
        a["error_rate"] = round(a["errors"] / a["calls"], 4) if a["calls"] else None
    tot["error_rate"] = round(tot["errors"] / tot["calls"], 4) if tot["calls"] else None
    out["_all"] = tot
    return out


def _main(argv: list[str] | None = None) -> int:
    """``python -m vernacular.gate.hook errors RUN.jsonl...`` prints per-run detector error rates."""
    import argparse
    import sys
    ap = argparse.ArgumentParser(prog="python -m vernacular.gate.hook")
    ap.add_argument("cmd", choices=["errors"])
    ap.add_argument("jsonl", nargs="+", type=Path)
    a = ap.parse_args(argv)
    recs = [json.loads(line) for p in a.jsonl for line in p.read_text().splitlines() if line.strip()]
    rates = detector_error_rates(recs)
    for run, v in rates.items():
        print(f"{run}\tcalls={v['calls']}\terrors={v['errors']}\tpair_errors={v['pair_errors']}"
              f"\terror_rate={v['error_rate']}")
    bad = [r for r, v in rates.items() if r != "_all" and v["errors"]]
    if bad:
        print(f"WARNING: {len(bad)} run(s) with gate detector errors (gate failed open there)", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
