"""Static interface index of a turn workspace (CONTRACT.md layout).

Walks every top-level package in the workspace ``W`` (the library copy, e.g.
``W/seaborn``, and the agent's own ``W/ext``) and records one :class:`Entry` per
module-level function, class, and method.  Pure ``ast``: nothing is imported or
executed, so a broken ``ext/`` file cannot crash the Map (it is skipped and
reported in ``Index.errors``).

Leakage guard: only files under ``W`` are read, and task artefacts that must
never reach the agent (``reference.py``, ``tests.py``, ``targets.json``, ...)
plus ``tests/`` directories and conftest files are skipped even if a harness
bug copies them into ``W``.
"""
from __future__ import annotations

import ast
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path

SELF_PACKAGE = "ext"

# Never index these, even if present in the workspace (leakage guard).
FORBIDDEN_FILES = {
    "reference.py", "tests.py", "targets.json", "intended_targets.json",
    "conftest.py", "requirement.md",
}
SKIP_DIRS = {"tests", "test", "testing", "__pycache__", ".git", ".venv",
             "venv", "node_modules", "build", "dist", "site-packages"}
# Dunder methods worth showing; others are noise for a reuse map.
KEEP_DUNDERS = {"__call__"}


@dataclass
class Entry:
    qname: str            # a.b.f / a.b.C / a.b.C.m
    kind: str             # function | class | method
    signature: str        # "(x, y=None) -> list"
    signature_bare: str   # same without default values / return, for long signatures
    doc: str              # first docstring line ('' if none)
    doc_body: str         # first docstring paragraph(s), for retrieval only
    params: list[str]
    file: str             # path relative to workspace, posix
    line: int
    loc: int
    is_private: bool
    origin: str           # "repo" | "self"
    body_names: list[str] = field(default_factory=list)  # identifiers called in body
    doc_full: str = ""    # whole cleaned docstring incl. numpydoc sections (retrieval only, capped)
    owner_private: bool = False  # the entry's own name (or its class's) starts with "_";
                                 # unlike is_private, ignores a private *module* path (v2 penalty)

    @property
    def name(self) -> str:
        return self.qname.rsplit(".", 1)[-1]

    @property
    def location(self) -> str:
        return f"{self.file}:{self.line}"

    def to_dict(self) -> dict:
        d = asdict(self)
        d["location"] = self.location
        return d


@dataclass
class Index:
    workspace: str
    entries: list[Entry]
    errors: list[str]

    def by_qname(self) -> dict[str, Entry]:
        return {e.qname: e for e in self.entries}


# ---------------------------------------------------------------- signatures

def _short(node: ast.AST | None, limit: int = 40) -> str:
    if node is None:
        return ""
    try:
        s = ast.unparse(node)
    except Exception:  # pragma: no cover - very old/odd nodes
        return "..."
    s = " ".join(s.split())
    return s if len(s) <= limit else s[: limit - 3] + "..."


def format_signature(args: ast.arguments, returns: ast.AST | None = None,
                     drop_first: bool = False, with_annotations: bool = False) -> str:
    """Compact signature: defaults kept (shortened), annotations dropped by default."""
    parts: list[str] = []
    posonly = list(args.posonlyargs)
    regular = list(args.args)
    allpos = posonly + regular
    defaults = [None] * (len(allpos) - len(args.defaults)) + list(args.defaults)
    if drop_first and allpos:
        allpos, defaults = allpos[1:], defaults[1:]
        if posonly:
            posonly = posonly[1:]

    def one(a: ast.arg, d: ast.AST | None) -> str:
        s = a.arg
        if with_annotations and a.annotation is not None:
            s += f": {_short(a.annotation, 25)}"
        if d is not None:
            s += f"={_short(d, 20)}"
        return s

    for i, (a, d) in enumerate(zip(allpos, defaults)):
        parts.append(one(a, d))
        if posonly and i == len(posonly) - 1:
            parts.append("/")
    if args.vararg:
        parts.append("*" + args.vararg.arg)
    elif args.kwonlyargs:
        parts.append("*")
    for a, d in zip(args.kwonlyargs, args.kw_defaults):
        parts.append(one(a, d))
    if args.kwarg:
        parts.append("**" + args.kwarg.arg)
    sig = "(" + ", ".join(parts) + ")"
    if returns is not None:
        sig += " -> " + _short(returns, 30)
    return sig


def bare_signature(args: ast.arguments, drop_first: bool = False) -> str:
    stripped = ast.arguments(posonlyargs=args.posonlyargs, args=args.args, vararg=args.vararg,
                             kwonlyargs=args.kwonlyargs, kw_defaults=[None] * len(args.kwonlyargs),
                             kwarg=args.kwarg, defaults=[])
    return format_signature(stripped, None, drop_first=drop_first)


def _param_names(args: ast.arguments) -> list[str]:
    names = [a.arg for a in args.posonlyargs + args.args + args.kwonlyargs]
    if args.vararg:
        names.append(args.vararg.arg)
    if args.kwarg:
        names.append(args.kwarg.arg)
    return [n for n in names if n not in ("self", "cls")]


DOC_FULL_CHARS = 4000


def _doc_parts(node: ast.AST) -> tuple[str, str]:
    doc = (ast.get_docstring(node, clean=True) or "").strip()
    if not doc:  # also whitespace-only docstrings (sympy has two)
        return "", ""
    lines = doc.splitlines()
    first = lines[0].strip()
    # Body for retrieval: text up to numpydoc section headers, capped.
    body: list[str] = []
    for ln in lines:
        s = ln.strip()
        if s in ("Parameters", "Returns", "Examples", "See Also", "Notes",
                 "Yields", "Raises", "References", "Attributes") or set(s) == {"-"}:
            break
        body.append(s)
    return first, " ".join(body)[:600]


def _called_names(fn: ast.AST) -> list[str]:
    out: list[str] = []
    for n in ast.walk(fn):
        if isinstance(n, ast.Call):
            f = n.func
            if isinstance(f, ast.Name):
                out.append(f.id)
            elif isinstance(f, ast.Attribute):
                out.append(f.attr)
    return out


def _private(parts: list[str]) -> bool:
    return any(p.startswith("_") and not (p.startswith("__") and p.endswith("__"))
               for p in parts)


# ---------------------------------------------------------------- walking

def module_name(rel: Path) -> str:
    parts = list(rel.with_suffix("").parts)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _index_file(ws: Path, path: Path, origin: str) -> list[Entry]:
    rel = path.relative_to(ws)
    mod = module_name(rel)
    tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"), filename=str(path))
    out: list[Entry] = []
    relposix = rel.as_posix()
    mod_private = _private(mod.split("."))

    def add(node, qparts: list[str], kind: str, sig: str, params: list[str], bare: str):
        first, body = _doc_parts(node)
        full = (ast.get_docstring(node, clean=True) or "")[:DOC_FULL_CHARS]
        qname = ".".join([mod] + qparts)
        out.append(Entry(
            qname=qname, kind=kind, signature=sig, signature_bare=bare, doc=first, doc_body=body,
            params=params, file=relposix, line=node.lineno,
            loc=(getattr(node, "end_lineno", node.lineno) or node.lineno) - node.lineno + 1,
            is_private=mod_private or _private(qparts), origin=origin,
            body_names=_called_names(node) if kind != "class" else [],
            doc_full=full, owner_private=_private(qparts),
        ))

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            add(node, [node.name], "function",
                format_signature(node.args, node.returns), _param_names(node.args),
                bare_signature(node.args))
        elif isinstance(node, ast.ClassDef):
            init = next((n for n in node.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                         and n.name == "__init__"), None)
            sig = format_signature(init.args, None, drop_first=True) if init else "()"
            bare = bare_signature(init.args, drop_first=True) if init else "()"
            add(node, [node.name], "class", sig, _param_names(init.args) if init else [], bare)
            for sub in node.body:
                if not isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                if sub.name.startswith("__") and sub.name.endswith("__") and sub.name not in KEEP_DUNDERS:
                    continue
                is_static = any(isinstance(d, ast.Name) and d.id == "staticmethod"
                                for d in sub.decorator_list)
                add(sub, [node.name, sub.name], "method",
                    format_signature(sub.args, sub.returns, drop_first=not is_static),
                    _param_names(sub.args), bare_signature(sub.args, drop_first=not is_static))
    return out


def iter_source_files(ws: Path):
    """Yield (path, origin) for every indexable .py file in top-level packages of ws."""
    for top in sorted(ws.iterdir()):
        if not top.is_dir() or top.name.startswith(".") or top.name in SKIP_DIRS:
            continue
        if not (top / "__init__.py").exists() and top.name != SELF_PACKAGE:
            continue
        origin = "self" if top.name == SELF_PACKAGE else "repo"
        from vernacular.gate.runtime import self_modules
        extra_self = self_modules()
        for root, dirs, files in os.walk(top):
            dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not d.startswith(".") and d.isidentifier())
            for f in sorted(files):
                if (f.endswith(".py") and f[:-3].isidentifier() and f not in FORBIDDEN_FILES
                        and not f.startswith("test_")):
                    p = Path(root) / f
                    o = origin
                    if extra_self:
                        rel = p.relative_to(ws).with_suffix("")
                        mod = ".".join(rel.parts[:-1] if rel.name == "__init__" else rel.parts)
                        if mod in extra_self:
                            o = "self"
                    yield p, o


_CACHE: dict[tuple, list[Entry]] = {}


def build_index(workspace: str | os.PathLike) -> Index:
    """Index all packages in ``workspace``. Repo files are cached by (path, mtime, size)."""
    ws = Path(workspace).resolve()
    entries: list[Entry] = []
    errors: list[str] = []
    for path, origin in iter_source_files(ws):
        try:
            st = path.stat()
            key = (str(path), st.st_mtime_ns, st.st_size, origin)
            got = _CACHE.get(key)
            if got is None:
                got = _index_file(ws, path, origin)
                _CACHE[key] = got
            entries.extend(got)
        except (SyntaxError, ValueError, OSError) as e:
            errors.append(f"{path.relative_to(ws).as_posix()}: {type(e).__name__}: {e}")
    return Index(workspace=str(ws), entries=entries, errors=errors)
