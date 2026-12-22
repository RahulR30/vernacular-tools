"""Gate candidate retrieval: for a new/changed function ``g``, find existing
functions ``f`` (repo internals + the agent's earlier ``ext/`` code) that are
likely duplicates, to hand to the behavioral checker (``equiv.py``).

Design (see lab/notes/W1-13.md for the numbers behind it):

* Pure ``ast`` + stdlib. Nothing from the workspace is imported or executed.
* Three non-neural retrievers, fused with weighted reciprocal-rank fusion:
    - ``lex``  BM25 over identifier sub-tokens (function/param/local/attribute
      names, string literals, docstring words).
    - ``ast``  tf-idf cosine over normalized AST parent>child / grandparent paths
      (identifiers and constants abstracted away).
    - ``sig``  signature / return-shape similarity (arity, defaults, *args,
      generator-ness, what is returned).
  An optional dense retriever (``dense``) plugs in any ``Embedder`` (e.g. a
  sentence-transformers code model loaded from a local path); it is off unless
  one is passed, because HuggingFace was not reachable from the lab container.

* Methodology rule 1 (SPEC.md): no callee-overlap features. The names of called
  functions/methods are NOT features (neither ``foo`` in ``foo(x)`` nor ``np``/
  ``bar`` in ``np.bar(x)``). Exceptions: Python builtins (``len``, ``sorted``)
  and builtin-container methods (``append``, ``items``, ...), which C_dup's
  "non-builtin callees" rule ignores anyway. ``include_callees=True`` exists
  only for the ablation that measures what the rule costs.

Typical use::

    idx = GateIndex.build(workspace)              # at turn start
    new = changed_functions(workspace, idx)       # at submit
    for g in new:
        for hit in idx.query(g, k=10):
            ...  # hit.record.qname, hit.score, hit.parts
"""
from __future__ import annotations

import ast
import builtins
import hashlib
import math
import os
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Protocol, Sequence

SELF_PACKAGE = "ext"
FORBIDDEN_FILES = {"reference.py", "tests.py", "targets.json",
                   "intended_targets.json", "conftest.py", "requirement.md"}
SKIP_DIRS = {"tests", "test", "testing", "__pycache__", ".git", ".venv", "venv",
             "build", "dist", "site-packages", "node_modules"}

BUILTIN_NAMES = frozenset(n for n in dir(builtins) if not n.startswith("_"))
# Methods of builtin containers/str: structural signal, not repo callees.
BUILTIN_METHODS = frozenset("""
append extend insert pop remove clear copy count index reverse sort
items keys values get setdefault update popitem fromkeys
add discard union intersection difference symmetric_difference issubset
issuperset isdisjoint intersection_update difference_update
join split rsplit strip lstrip rstrip startswith endswith replace lower upper
format encode decode find rfind splitlines partition isdigit isalpha
""".split())

STOPWORDS = frozenset("""
the a an of to in is it be for and or if on as by with this that are from not
none true false return returns parameters parameter param type optional
default self cls kwargs args kws obj value values data
""".split())

DEFAULT_WEIGHTS = {"lex": 1.0, "ast": 1.0, "sig": 0.5, "dense": 1.0}
RRF_K = 60


# ----------------------------------------------------------------- records

@dataclass
class FuncRecord:
    qname: str
    name: str
    file: str
    lineno: int
    end_lineno: int
    origin: str                      # "repo" | "self" | "query"
    source: str
    is_method: bool
    sig: dict
    lex: Counter = field(repr=False, default_factory=Counter)
    astf: Counter = field(repr=False, default_factory=Counter)
    n_nodes: int = 0

    @property
    def body_hash(self) -> str:
        return hashlib.sha1(_normalized_dump(self.source).encode()).hexdigest()


@dataclass
class Hit:
    record: FuncRecord
    score: float
    parts: dict          # retriever -> (rank, raw score)


class Embedder(Protocol):
    name: str

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        ...


# ----------------------------------------------------------------- tokens

_CAMEL = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|\d+")


def subtokens(ident: str) -> list[str]:
    """``_plainBFS_v2`` -> ['plain', 'bfs', 'v']; drops 1-char and stopwords."""
    out = []
    for part in ident.split("_"):
        for t in _CAMEL.findall(part):
            t = t.lower()
            if len(t) > 1 and not t.isdigit() and t not in STOPWORDS:
                out.append(_stem(t))
    return out


def _stem(t: str) -> str:
    # Tiny suffix stripper: 'colors'->'color', 'neighbors'->'neighbor'.
    if len(t) > 4 and t.endswith("ies"):
        return t[:-3] + "y"
    if len(t) > 3 and t.endswith("s") and not t.endswith("ss"):
        return t[:-1]
    return t


def _words(text: str, limit: int = 400) -> list[str]:
    out = []
    for w in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", text[:limit]):
        out.extend(subtokens(w))
    return out


def _callee_names(fn: ast.AST) -> set[int]:
    """ids of Name/Attribute nodes that are call targets (to exclude)."""
    ids: set[int] = set()
    for node in ast.walk(fn):
        if isinstance(node, ast.Call):
            f = node.func
            ids.add(id(f))
            if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name):
                ids.add(id(f.value))   # module alias in np.foo(...)
    return ids


def _is_builtin_call(f: ast.AST) -> str | None:
    if isinstance(f, ast.Name) and f.id in BUILTIN_NAMES:
        return f.id
    if isinstance(f, ast.Attribute) and f.attr in BUILTIN_METHODS:
        return "." + f.attr
    return None


def _docstring(fn) -> str:
    try:
        return ast.get_docstring(fn) or ""
    except Exception:
        return ""


def lexical_features(fn: ast.FunctionDef, class_name: str | None = None,
                     include_callees: bool = False) -> Counter:
    c: Counter = Counter()
    for t in subtokens(fn.name):
        c[t] += 3
    if class_name:
        for t in subtokens(class_name):
            c[t] += 1
    excl = set() if include_callees else _callee_names(fn)
    doc = _docstring(fn)
    if doc:
        c.update(_words(doc.split("\n\n")[0], 400))
    body = fn.body[1:] if doc and fn.body else fn.body
    nodes = [fn.args] + body
    for root in nodes:
        for node in ast.walk(root):
            if isinstance(node, ast.Call):
                b = _is_builtin_call(node.func)
                if b and not include_callees:
                    c.update(subtokens(b.lstrip(".")))
                continue
            if id(node) in excl:
                continue
            if isinstance(node, ast.Name):
                c.update(subtokens(node.id))
            elif isinstance(node, ast.arg):
                c.update(subtokens(node.arg))
            elif isinstance(node, ast.Attribute):
                c.update(subtokens(node.attr))
            elif isinstance(node, ast.keyword) and node.arg:
                c.update(subtokens(node.arg))
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                c.update(_words(node.value, 120))
    return c


def _const_tag(v) -> str:
    if v is None:
        return "None"
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, int):
        return f"int{v}" if -2 <= v <= 2 else "int"
    if isinstance(v, float):
        return "float"
    if isinstance(v, str):
        return "str"
    return type(v).__name__


def _label(node: ast.AST, excl: set[int]) -> str | None:
    """Normalized node label; identifiers abstracted, callees -> CALL."""
    if isinstance(node, (ast.Load, ast.Store, ast.Del)):
        return None
    if isinstance(node, ast.Constant):
        return "C:" + _const_tag(node.value)
    if isinstance(node, ast.Call):
        b = _is_builtin_call(node.func)
        return f"Call:{b}" if b else "Call"
    if id(node) in excl:
        return "CALLEE"
    if isinstance(node, ast.Name):
        return "Name"
    if isinstance(node, (ast.operator, ast.cmpop, ast.boolop, ast.unaryop)):
        return type(node).__name__
    return type(node).__name__


def ast_features(fn: ast.FunctionDef) -> tuple[Counter, int]:
    """Bag of normalized parent>child and grandparent>parent>child paths."""
    excl = _callee_names(fn)
    c: Counter = Counter()
    n = 0
    doc = _docstring(fn)
    body = fn.body[1:] if doc and fn.body else fn.body
    stack = [(s, "Body", "FunctionDef") for s in body]
    while stack:
        node, par, gp = stack.pop()
        lab = _label(node, excl)
        if lab is None:
            continue
        n += 1
        c[f"{par}>{lab}"] += 1
        c[f"{gp}>{par}>{lab}"] += 1
        if isinstance(node, ast.Call) or lab == "CALLEE":
            kids = list(node.args) + [k.value for k in node.keywords] \
                if isinstance(node, ast.Call) else []
        else:
            kids = list(ast.iter_child_nodes(node))
        for k in kids:
            stack.append((k, lab, par))
    return c, n


def _ret_kind(e: ast.AST | None) -> str:
    if e is None:
        return "none"
    if isinstance(e, ast.Constant):
        return "none" if e.value is None else _const_tag(e.value).rstrip("-0123456789")
    if isinstance(e, ast.Tuple):
        return f"tuple{len(e.elts)}"
    if isinstance(e, (ast.List, ast.ListComp)):
        return "list"
    if isinstance(e, (ast.Dict, ast.DictComp)):
        return "dict"
    if isinstance(e, (ast.Set, ast.SetComp)):
        return "set"
    if isinstance(e, (ast.Compare, ast.BoolOp)) or (
            isinstance(e, ast.UnaryOp) and isinstance(e.op, ast.Not)):
        return "bool"
    if isinstance(e, ast.Call):
        b = _is_builtin_call(e.func)
        if b in ("list", "dict", "set", "tuple", "sorted", "bool", "int",
                 "float", "str", "len", "all", "any", "sum", "max", "min"):
            return {"sorted": "list", "len": "int", "all": "bool",
                    "any": "bool", "sum": "num", "max": "num", "min": "num",
                    "int": "num", "float": "num"}.get(b, b)
        return "call"
    if isinstance(e, ast.BinOp):
        return "num"
    if isinstance(e, ast.Name):
        return "name"
    return "other"


def signature_features(fn: ast.FunctionDef, is_method: bool) -> dict:
    a = fn.args
    pos = list(a.posonlyargs) + list(a.args)
    if is_method and pos and pos[0].arg in ("self", "cls"):
        pos = pos[1:]
    n_params = len(pos) + len(a.kwonlyargs)
    n_defaults = len(a.defaults) + sum(d is not None for d in a.kw_defaults)
    gen = False
    rets: Counter = Counter()
    stack = list(fn.body)
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                             ast.Lambda, ast.ClassDef)):
            continue
        if isinstance(node, (ast.Yield, ast.YieldFrom)):
            gen = True
        if isinstance(node, ast.Return):
            rets[_ret_kind(node.value)] += 1
        stack.extend(ast.iter_child_nodes(node))
    if not rets and not gen:
        rets["none"] += 1
    kinds = sorted(k for k in rets if k not in ("none",)) or ["none"]
    raises = any(isinstance(n, ast.Raise) for n in ast.walk(fn))
    return {"n_params": n_params, "n_required": n_params - n_defaults,
            "varargs": a.vararg is not None, "kwargs": a.kwarg is not None,
            "generator": gen, "returns": kinds, "raises": raises,
            "has_return_ann": fn.returns is not None}


def signature_similarity(q: dict, d: dict) -> float:
    s = 0.0
    s += 1.0 / (1 + abs(q["n_params"] - d["n_params"]))
    s += 0.5 / (1 + abs(q["n_required"] - d["n_required"]))
    s += 0.5 * (q["varargs"] == d["varargs"]) + 0.25 * (q["kwargs"] == d["kwargs"])
    s += 1.0 * (q["generator"] == d["generator"])
    qr, dr = set(q["returns"]), set(d["returns"])
    # 'name' / 'call' are uninformative return kinds: half credit.
    inter = qr & dr
    if inter:
        s += 1.0 if inter - {"name", "call", "other"} else 0.5
    s += 0.25 * (q["raises"] == d["raises"])
    return s / 4.5


# ----------------------------------------------------------------- extraction

def _is_stub(fn: ast.FunctionDef) -> bool:
    body = fn.body[1:] if _docstring(fn) else fn.body
    if not body:
        return True
    if len(body) == 1:
        s = body[0]
        if isinstance(s, ast.Pass) or (
                isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant)):
            return True
        if isinstance(s, ast.Raise) and s.exc is not None:
            e = s.exc.func if isinstance(s.exc, ast.Call) else s.exc
            if isinstance(e, ast.Name) and e.id == "NotImplementedError":
                return True
    return False


def make_record(fn: ast.FunctionDef, src_lines: list[str] | str, module: str,
                file: str = "", origin: str = "repo", class_name: str | None = None,
                include_callees: bool = False) -> FuncRecord:
    if isinstance(src_lines, str):
        src_lines = src_lines.splitlines()
    start = min([fn.lineno] + [d.lineno for d in fn.decorator_list])
    end = fn.end_lineno or fn.lineno
    source = "\n".join(src_lines[start - 1:end])
    qual = f"{module}.{class_name}.{fn.name}" if class_name else f"{module}.{fn.name}"
    qual = qual.lstrip(".")
    astf, n = ast_features(fn)
    return FuncRecord(
        qname=qual, name=fn.name, file=file, lineno=fn.lineno, end_lineno=end,
        origin=origin, source=source, is_method=class_name is not None,
        sig=signature_features(fn, class_name is not None),
        lex=lexical_features(fn, class_name, include_callees), astf=astf,
        n_nodes=n)


def records_from_source(src: str, module: str, file: str = "", origin: str = "repo",
                        include_stubs: bool = False,
                        include_callees: bool = False) -> list[FuncRecord]:
    """Module-level functions and methods of module-level classes (nested
    functions are not callable by the agent, so they are not candidates)."""
    tree = ast.parse(src)
    lines = src.splitlines()
    out = []
    fdefs = (ast.FunctionDef, ast.AsyncFunctionDef)
    for node in tree.body:
        if isinstance(node, fdefs):
            pairs = [(node, None)]
        elif isinstance(node, ast.ClassDef):
            pairs = [(m, node.name) for m in node.body if isinstance(m, fdefs)]
        else:
            continue
        for fn, cls in pairs:
            if not include_stubs and _is_stub(fn):
                continue
            out.append(make_record(fn, lines, module, file, origin, cls,
                                   include_callees))
    return out


def iter_workspace_files(workspace: str | os.PathLike) -> Iterable[tuple[Path, str]]:
    """(path, module) for every indexable .py file in top-level packages of W."""
    W = Path(workspace)
    for top in sorted(p for p in W.iterdir() if p.is_dir()):
        if top.name in SKIP_DIRS or top.name.startswith("."):
            continue
        if not (top / "__init__.py").exists():
            continue
        for dirpath, dirnames, filenames in os.walk(top):
            dirnames[:] = sorted(d for d in dirnames
                                 if d not in SKIP_DIRS and not d.startswith(".") and d.isidentifier())
            for fname in sorted(filenames):
                if not fname.endswith(".py") or fname in FORBIDDEN_FILES or not fname[:-3].isidentifier():
                    continue
                if fname.startswith("test_") or fname.endswith("_test.py"):
                    continue
                p = Path(dirpath) / fname
                rel = p.relative_to(W).with_suffix("")
                parts = list(rel.parts)
                if parts[-1] == "__init__":
                    parts = parts[:-1]
                yield p, ".".join(parts)


def records_from_workspace(workspace, include_callees: bool = False,
                           errors: list | None = None) -> list[FuncRecord]:
    W = Path(workspace)
    out = []
    for p, mod in iter_workspace_files(W):
        from vernacular.gate.runtime import is_self_module
        origin = "self" if is_self_module(mod, SELF_PACKAGE) else "repo"
        try:
            src = p.read_text(encoding="utf-8")
            out.extend(records_from_source(src, mod, p.relative_to(W).as_posix(),
                                           origin, include_callees=include_callees))
        except (SyntaxError, UnicodeDecodeError, ValueError) as e:
            if errors is not None:
                errors.append(f"{p}: {type(e).__name__}: {e}")
    return out


def _normalized_dump(source: str) -> str:
    import textwrap
    try:
        return ast.dump(ast.parse(textwrap.dedent(source)))
    except SyntaxError:
        return source


# ----------------------------------------------------------------- index

class _Sparse:
    """Inverted index over Counters; BM25 or tf-idf cosine scoring."""

    def __init__(self, docs: list[Counter], mode: str, k1=1.2, b=0.75):
        self.mode, self.k1, self.b = mode, k1, b
        self.N = len(docs)
        self.df: Counter = Counter()
        for d in docs:
            self.df.update(d.keys())
        self.post: dict[str, list[tuple[int, float]]] = defaultdict(list)
        lens = [sum(d.values()) for d in docs]
        self.avgdl = (sum(lens) / len(lens)) if lens else 1.0
        for i, d in enumerate(docs):
            if mode == "bm25":
                norm = k1 * (1 - b + b * lens[i] / (self.avgdl or 1))
                for t, tf in d.items():
                    self.post[t].append((i, tf * (k1 + 1) / (tf + norm)))
            else:
                w = {t: (1 + math.log(tf)) * self.idf(t) for t, tf in d.items()}
                nrm = math.sqrt(sum(v * v for v in w.values())) or 1.0
                for t, v in w.items():
                    self.post[t].append((i, v / nrm))

    def idf(self, t: str) -> float:
        n = self.df.get(t, 0)
        if self.mode == "bm25":
            return math.log(1 + (self.N - n + 0.5) / (n + 0.5))
        return math.log((1 + self.N) / (1 + n)) + 1

    def score(self, q: Counter) -> dict[int, float]:
        out: dict[int, float] = defaultdict(float)
        if self.mode == "bm25":
            for t in q:
                if t in self.post:
                    idf = self.idf(t)
                    for i, w in self.post[t]:
                        out[i] += idf * w
        else:
            w = {t: (1 + math.log(tf)) * self.idf(t) for t, tf in q.items() if tf > 0}
            nrm = math.sqrt(sum(v * v for v in w.values())) or 1.0
            for t, v in w.items():
                for i, dv in self.post.get(t, ()):
                    out[i] += dv * v / nrm
        return out


class GateIndex:
    """Candidate retriever over existing functions of a workspace."""

    def __init__(self, records: list[FuncRecord], embedder: Embedder | None = None,
                 weights: dict | None = None, include_callees: bool = False):
        self.records = records
        self.include_callees = include_callees
        self.weights = dict(DEFAULT_WEIGHTS if weights is None else weights)
        self._lex = _Sparse([r.lex for r in records], "bm25")
        self._ast = _Sparse([r.astf for r in records], "tfidf")
        self.embedder = embedder
        self._emb = None
        if embedder is not None:
            self._emb = [_unit(v) for v in embedder.embed([embed_text(r) for r in records])]
        self.by_qname = {r.qname: i for i, r in enumerate(records)}

    @classmethod
    def build(cls, workspace, **kw) -> "GateIndex":
        inc = kw.get("include_callees", False)
        errors: list[str] = []
        idx = cls(records_from_workspace(workspace, inc, errors), **kw)
        idx.errors = errors
        return idx

    def add(self, records: list[FuncRecord]) -> "GateIndex":
        """Return a new index with ``records`` added (e.g. a turn's ext/ code)."""
        keep = [r for r in self.records if r.qname not in {x.qname for x in records}]
        return GateIndex(keep + list(records), self.embedder, self.weights,
                         self.include_callees)

    # -- per-retriever scores -------------------------------------------------
    def scores(self, q: FuncRecord) -> dict[str, dict[int, float]]:
        out = {"lex": self._lex.score(q.lex), "ast": self._ast.score(q.astf),
               "sig": {i: signature_similarity(q.sig, r.sig)
                       for i, r in enumerate(self.records)}}
        if self._emb is not None:
            qv = _unit(self.embedder.embed([embed_text(q)])[0])
            out["dense"] = {i: sum(a * b for a, b in zip(qv, v))
                            for i, v in enumerate(self._emb)}
        return out

    def query(self, q: FuncRecord | str, k: int = 10, exclude: Iterable[str] = (),
              methods: Sequence[str] | None = None, fusion: str = "rrf",
              min_nodes: int = 0) -> list[Hit]:
        """Top-k candidates for ``q`` (a FuncRecord or a single-function source).

        ``methods``: which retrievers to fuse (default: all with weight > 0).
        ``fusion``: "rrf" (weighted reciprocal rank) or "z" (weighted z-score sum).
        """
        if isinstance(q, str):
            recs = records_from_source(q, "", origin="query", include_stubs=True,
                                       include_callees=self.include_callees)
            if len(recs) != 1:
                raise ValueError(f"expected one function, got {len(recs)}")
            q = recs[0]
        excl = set(exclude) | {q.qname}
        per = self.scores(q)
        methods = [m for m in (methods or per) if m in per and self.weights.get(m, 0) > 0]
        fused: dict[int, float] = defaultdict(float)
        parts: dict[int, dict] = defaultdict(dict)
        for m in methods:
            sc = per[m]
            ranked = sorted(sc.items(), key=lambda kv: -kv[1])
            if fusion == "z":
                vals = list(sc.values()) or [0.0]
                mu = sum(vals) / len(self.records)
                sd = math.sqrt(sum((v - mu) ** 2 for v in vals) / len(self.records)) or 1.0
            for rank, (i, s) in enumerate(ranked):
                parts[i][m] = (rank + 1, round(s, 4))
                if fusion == "rrf":
                    fused[i] += self.weights[m] / (RRF_K + rank + 1)
                else:
                    fused[i] += self.weights[m] * (s - mu) / sd
        hits = []
        for i, s in sorted(fused.items(), key=lambda kv: -kv[1]):
            r = self.records[i]
            if r.qname in excl or r.n_nodes < min_nodes:
                continue
            hits.append(Hit(r, s, parts[i]))
            if len(hits) >= k:
                break
        return hits


def embed_text(r: FuncRecord) -> str:
    return r.source[:2000]


def _unit(v):
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


class SentenceTransformerEmbedder:
    """Optional dense backend. Needs ``sentence-transformers`` and a model that is
    available locally (path or cached id); not exercised in the lab container."""

    def __init__(self, model: str):
        from sentence_transformers import SentenceTransformer  # type: ignore
        self.name = model
        self._m = SentenceTransformer(model, device="cpu", trust_remote_code=True)

    def embed(self, texts):
        return self._m.encode(list(texts), batch_size=32,
                              normalize_embeddings=True).tolist()


# ----------------------------------------------------------------- submission

def changed_functions(workspace, baseline: GateIndex | dict[str, str],
                      package: str = SELF_PACKAGE) -> list[FuncRecord]:
    """Functions under ``W/<package>`` that are new or whose body changed
    relative to ``baseline`` (an index built at turn start, or qname->body_hash)."""
    if isinstance(baseline, GateIndex):
        baseline = {r.qname: r.body_hash for r in baseline.records}
    out = []
    for r in records_from_workspace(workspace):
        if r.qname.split(".")[0] != package:
            continue
        if baseline.get(r.qname) != r.body_hash:
            out.append(r)
    return out


# ----------------------------------------------------------------- entry points
# (called by W1-12's detect(); cached per workspace so the index is built once
#  per turn: ~0.9 s seaborn, ~3 s networkx)

_CACHE: dict[str, tuple[tuple, GateIndex]] = {}


def _fingerprint(ws: Path) -> tuple:
    return tuple((str(p), p.stat().st_mtime_ns, p.stat().st_size)
                 for p, _ in iter_workspace_files(ws))


def get_index(before_ws, **kw) -> GateIndex:
    """Index of ``before_ws`` (cached; rebuilt if any .py file changed)."""
    ws = Path(before_ws).resolve()
    key = str(ws) + repr(sorted(kw.items(), key=lambda t: t[0]))
    fp = _fingerprint(ws)
    hit = _CACHE.get(key)
    if hit is None or hit[0] != fp:
        hit = (fp, GateIndex.build(ws, **kw))
        _CACHE[key] = hit
    return hit[1]


def _resolve_query(g: str | FuncRecord, workspaces: Sequence) -> FuncRecord:
    if isinstance(g, FuncRecord):
        return g
    if "\n" in g or g.lstrip().startswith(("def ", "async def ", "@")):
        recs = records_from_source(g, "", origin="query", include_stubs=True)
        if len(recs) != 1:
            raise ValueError(f"g source must hold exactly one function, got {len(recs)}")
        return recs[0]
    for ws in workspaces:          # g is a qname: look it up in the given workspaces
        if ws is None:
            continue
        for r in records_from_workspace(ws):
            if r.qname == g:
                return r
    raise KeyError(f"function {g!r} not found in {[str(w) for w in workspaces if w]}")


def candidates(before_ws, g: str | FuncRecord, k: int = 10, after_ws=None,
               exclude: Iterable[str] = ()) -> list[str]:
    """Top-k existing qnames (repo + earlier ext/) in ``before_ws`` likely to
    duplicate ``g``. ``g``: a single-function source string, a FuncRecord, or a
    qname (resolved in ``after_ws`` first, then ``before_ws``). g's own qname
    (e.g. its pre-edit version) is never returned."""
    q = _resolve_query(g, [after_ws, before_ws])
    return [h.record.qname for h in get_index(before_ws).query(q, k=k, exclude=exclude)]


def candidates_for_submission(before_ws, after_ws, k: int = 10,
                              package: str = SELF_PACKAGE) -> dict[str, list[str]]:
    """{g_qname: top-k candidate qnames} for every new/changed function under
    ``after_ws/<package>`` relative to ``before_ws``."""
    idx = get_index(before_ws)
    return {g.qname: [h.record.qname for h in idx.query(g, k=k)]
            for g in changed_functions(after_ws, idx, package)}
