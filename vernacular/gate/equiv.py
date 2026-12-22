"""Behavioral-equivalence checker for the Gate.

Decide whether a candidate function ``g`` (new in the agent's submission)
duplicates an existing function ``f`` (repo internal or the agent's earlier
code) by running both on shared inputs and comparing outputs.

Pipeline (``check_equivalence``):
  1. load g and f (from qualified names on a workspace ``sys.path``, or from source);
  2. candidate argument maps g->f (:func:`inputs.candidate_mappings`);
  3. inputs = harvested inputs of f (real values) + synthesized inputs for f and
     for g (translated through the map);
  4. run f once per input (seeded, deep-copied, per-call timeout, Agg backend,
     stdout swallowed), run g per (map, input), compare with :func:`values_equal`;
  5. verdict per map; best map wins.

Verdict rules (defaults):
  * ``equivalent``: some map has >= ``min_agree`` non-trivial agreements, no
    counterexample, and >= 2 distinct outputs (unless f takes no varying input).
  * ``not_equivalent``: every map has a counterexample (evidence is the best
    map's first counterexample).
  * ``inconclusive``: otherwise (too few valid inputs, only trivial/opaque
    outputs, crashes, timeouts, nondeterminism...).

Agreement semantics: both raise the same exception type = agree (weak, not
counted as non-trivial).  On a *synthesized* input, f raising while g returns
means the input is outside f's domain: skipped.  g raising while f returns is
always a counterexample; on harvested inputs any one-sided raise is.

Never uses call-graph / callee overlap (SPEC methodology rule 1).

Sandbox: by default the whole check runs in a fresh subprocess with a wall
timeout; per-call timeouts use ``SIGALRM`` inside it.  This isolates crashes,
hangs, global state and plotting; it is *not* a security sandbox.
"""
from __future__ import annotations

import contextlib
import copy
import inspect
import io
import itertools
import linecache
import math
import os
import pickle
import random
import signal
import subprocess
import sys
import tempfile
import time
import types
from dataclasses import asdict, dataclass, field
from typing import Any, Callable

from vernacular.gate import inputs as inp
from vernacular.gate import runtime as _rt

EQUIVALENT = "equivalent"
NOT_EQUIVALENT = "not_equivalent"
INCONCLUSIVE = "inconclusive"


# --------------------------------------------------------------------------
# Function references (picklable descriptions of g / f)
# --------------------------------------------------------------------------

@dataclass
class FuncRef:
    """Where to find a function.

    Either ``qname`` (``a.b.f`` or ``a.b.C.m`` importable with ``sys_path``
    prepended), or ``source`` + ``name`` (code exec'd in a fresh module named
    ``module`` -- for candidate functions not yet on disk; ``name`` may be dotted,
    ``C.m``).  A method (``C.m``, incl. ``C.__call__``) loads unbound; use
    :func:`load_variants` to get callables bound to constructed instances, or set
    ``init`` (constructor kwargs) to have :meth:`load` bind it.
    """
    qname: str | None = None
    source: str | None = None
    name: str | None = None
    module: str = "_vern_candidate"
    sys_path: list[str] = field(default_factory=list)
    package: str | None = None   # for source refs: lets ``from .x import y`` resolve
    init: dict | None = None     # constructor kwargs when the ref is a method
    pool_key: str | None = None  # qname whose harvested pools feed this ref (source refs)

    def label(self) -> str:
        return self.qname or f"{self.module}.{self.name}"

    def key(self) -> str | None:
        return self.pool_key or self.qname

    def load_raw(self) -> Callable:
        for p in reversed(self.sys_path):
            if p not in sys.path:
                sys.path.insert(0, p)
        if self.qname:
            return inp._resolve(self.qname)
        mod = sys.modules.get(self.module)
        if mod is None or getattr(mod, "__vern_source__", None) != self.source:
            mod = types.ModuleType(self.module)
            mod.__file__ = f"<{self.module}>"
            mod.__vern_source__ = self.source
            if self.package is not None:
                mod.__package__ = self.package
            sys.modules[self.module] = mod
            # make inspect.getsource work on source refs (constants for boundary inputs)
            lines = self.source.splitlines(True)
            linecache.cache[mod.__file__] = (len(self.source), None, lines, mod.__file__)
            exec(compile(self.source, mod.__file__, "exec"), mod.__dict__)
        obj = mod
        for part in self.name.split("."):
            obj = getattr(obj, part)
        return obj

    def method_owner(self) -> tuple[type, str] | None:
        """``(cls, attr)`` if this ref names an instance method, else None."""
        path = self.qname or f"{self.module}.{self.name}"
        if self.qname is None and "." not in self.name:
            return None
        parent_path, _, attr = path.rpartition(".")
        try:
            if self.qname:
                parent = inp._resolve(parent_path)
            else:
                self.load_raw()
                parent = sys.modules[self.module]
                for part in self.name.split(".")[:-1]:
                    parent = getattr(parent, part)
        except Exception:
            return None
        return _instance_method(parent, attr)

    def load(self) -> Callable:
        obj = self.load_raw()
        if self.init is not None:
            own = self.method_owner()
            if own is not None:
                return bind_method(own[0], own[1], self.init)
        return obj


def _instance_method(parent: Any, attr: str) -> tuple[type, str] | None:
    if not isinstance(parent, type):
        return None
    try:
        raw = inspect.getattr_static(parent, attr)
    except AttributeError:
        return None
    if isinstance(raw, (staticmethod, classmethod)) or not callable(raw):
        return None
    if isinstance(raw, types.FunctionType):
        return parent, attr
    return None


def bind_method(cls: type, attr: str, init: dict) -> Callable:
    """A plain function with ``cls.attr``'s signature minus ``self`` that builds a fresh
    ``cls(**init)`` (deep-copied) on every call and calls the method on it."""
    meth = getattr(cls, attr)
    sig = inspect.signature(meth)
    params = list(sig.parameters.values())[1:]
    try:
        init_sig = inspect.signature(cls)
    except (TypeError, ValueError):
        init_sig = inspect.Signature()

    def call(*args, **kwargs):
        a, k = inp.build_call(init_sig, copy.deepcopy(dict(init)))
        inst = cls(*a, **k)
        return getattr(inst, attr)(*args, **kwargs)
    call.__signature__ = sig.replace(parameters=params)
    call.__name__ = attr if attr != "__call__" else cls.__name__
    call.__qualname__ = f"{cls.__qualname__}.{attr}"
    call.__module__ = cls.__module__
    call.__doc__ = meth.__doc__
    call.__vern_source__ = None
    call.__vern_init__ = dict(init)
    call.__vern_method__ = (cls, attr)
    return call


def construction_kwargs(cls: type, pools: list[dict] | None = None, max_n: int = 3,
                        per_call_timeout: float = 2.0) -> list[dict]:
    """Up to ``max_n`` constructor kwarg sets for ``cls`` that construct without error:
    no-arg construction first (if every parameter has a default), then harvested
    ``__init__`` inputs (library pools / turn-start harvest), then synthesized ones."""
    try:
        isig = inp.signature_of(cls.__init__)
    except (TypeError, ValueError):
        isig = None
    cands: list[dict] = [{}]
    cands += list(pools or [])
    if isig is not None:
        try:
            cands += inp.synthesize(cls.__init__, max_inputs=4)
        except Exception:
            pass
    out, seen = [], set()
    for kw in cands:
        k = inp._key(sorted(kw.items(), key=lambda t: t[0]))
        if k in seen:
            continue
        seen.add(k)
        o = run_call(cls, kw, per_call_timeout)
        if o.kind == "ok":
            out.append(kw)
            if len(out) >= max_n:
                break
    return out


def load_variants(ref: "FuncRef", init_pools: list[dict] | None = None,
                  max_n: int = 3) -> list[tuple[str, Callable]]:
    """``[(label, callable)]``: one entry for a function; for an instance method one
    entry per working construction (see :func:`construction_kwargs`)."""
    if ref.init is not None:
        return [(ref.label(), ref.load())]
    own = ref.method_owner()
    if own is None:
        return [(ref.label(), ref.load())]
    cls, attr = own
    out = []
    for kw in construction_kwargs(cls, init_pools, max_n=max_n):
        args = ", ".join(f"{k}={_short(x, 30)}" for k, x in kw.items())
        out.append((f"{ref.label()} on {cls.__name__}({args})",
                    bind_method(cls, attr, kw)))
    return out


# --------------------------------------------------------------------------
# Robust equality
# --------------------------------------------------------------------------

class _Opaque:
    """Marker: outputs we can only compare by type (Figures, Axes, ...)."""


def is_opaque(x: Any) -> bool:
    mod = type(x).__module__ or ""
    if mod.startswith("matplotlib") and not _is_cmap(x):
        return True
    return False


def _is_cmap(x: Any) -> bool:
    try:
        import matplotlib.colors as mcolors
        return isinstance(x, mcolors.Colormap)
    except ImportError:  # pragma: no cover
        return False


def _to_rgba(x: Any):
    """RGBA tuple if ``x`` looks like a single matplotlib color, else None."""
    if isinstance(x, str):
        pass
    elif isinstance(x, (tuple, list)) and len(x) in (3, 4) and all(
            isinstance(v, (int, float)) and not isinstance(v, bool) for v in x):
        if not all(0 <= v <= 1 for v in x):
            return None
    else:
        try:
            import numpy as np
            if isinstance(x, np.ndarray) and x.shape in ((3,), (4,)) and x.dtype.kind == "f":
                x = tuple(x.tolist())
            else:
                return None
        except ImportError:  # pragma: no cover
            return None
    try:
        import matplotlib.colors as mcolors
        return mcolors.to_rgba(x)
    except Exception:
        return None


def _color_tol(a: Any, b: Any) -> float:
    """Hex strings carry 8 bits per channel: allow half a step (W1-02's to_hex finding)."""
    if any(isinstance(x, str) and x.startswith("#") for x in (a, b)):
        return 0.51 / 255
    return 1e-6


def _num(x: Any):
    """Python float/int/complex for numeric scalars (not bool/str), else None."""
    try:
        import numpy as np
        if isinstance(x, np.generic) and x.dtype.kind in "iufcb":
            x = x.item()
    except ImportError:  # pragma: no cover
        pass
    if isinstance(x, bool):
        return None
    if isinstance(x, (int, float, complex)):
        return x
    return None


def _close(a, b, rtol, atol) -> bool:
    if isinstance(a, complex) or isinstance(b, complex):
        return abs(a - b) <= atol + rtol * abs(b)
    if math.isnan(a) and math.isnan(b):
        return True
    if math.isinf(a) or math.isinf(b):
        return a == b
    return abs(a - b) <= atol + rtol * abs(b)


def _runtime_made(fn) -> bool:
    q = getattr(fn, "__qualname__", "")
    return "<locals>" in q or q.endswith("<lambda>")


def _closures_equal(a, b, kw) -> tuple[bool, str]:
    """Two closures made at runtime are equal when they agree on a few probe arguments. Returns
    ("uncomparable: ...") when no probe could be run on both, which _judge treats as a skip."""
    import inspect
    import signal as _sig

    def arity(fn):
        try:
            ps = [p for p in inspect.signature(fn).parameters.values()
                  if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD) and p.default is p.empty]
            return len(ps)
        except (TypeError, ValueError):
            return None
    n = arity(a)
    if n is None or n != arity(b) or n > 2:
        return False, f"uncomparable: callables {_short(a)} vs {_short(b)}"
    try:
        import numpy as np
        one = [np.array([0.25, 1.0, 4.0]), 0.5, 3, "a", [1, 2, 3]]
    except ImportError:
        one = [0.5, 3, "a", [1, 2, 3]]
    probes = {0: [()], 1: [(x,) for x in one], 2: [(1, 2), (0.5, 3.0), ("a", "a"), ("a", "b")]}[n]
    use_alarm = hasattr(_sig, "setitimer") and __import__("threading").current_thread() is \
        __import__("threading").main_thread()

    def call(fn, args):
        old = None
        try:
            if use_alarm:
                def _raise(*_):
                    raise TimeoutError
                old = _sig.signal(_sig.SIGALRM, _raise)
                _sig.setitimer(_sig.ITIMER_REAL, 0.5)
            return "ok", fn(*copy.deepcopy(args))
        except BaseException as e:  # noqa: BLE001
            if isinstance(e, KeyboardInterrupt):
                raise
            return "raise", type(e).__name__
        finally:
            if use_alarm:
                _sig.setitimer(_sig.ITIMER_REAL, 0)
                if old is not None:
                    _sig.signal(_sig.SIGALRM, old)
    compared = 0
    for args in probes:
        (ka, va), (kb, vb) = call(a, args), call(b, args)
        if ka == "ok" and kb == "ok":
            ok, why = values_equal(va, vb, **kw)
            if not ok:
                return False, f"callables differ on {_short(args)}: {why}"
            compared += 1
        elif ka != kb:
            return False, f"callables differ on {_short(args)}: one raised {va if ka == 'raise' else vb}"
    if not compared:
        return False, f"uncomparable: callables {_short(a)} vs {_short(b)} (no probe ran on both)"
    return True, ""


def values_equal(a: Any, b: Any, rtol: float = 1e-6, atol: float = 1e-9,
                 ignore_index: bool = True, strict_types: bool = False,
                 _depth: int = 0) -> tuple[bool, str]:
    """Robust structural equality. Returns ``(equal, reason_if_not)``.

    Lenient by default about container types (list vs tuple vs ndarray vs
    Series), numeric widths, and color formats ('red' == '#ff0000' ==
    (1, 0, 0)); pandas index/name ignored unless ``ignore_index=False``.
    """
    kw = dict(rtol=rtol, atol=atol, ignore_index=ignore_index, strict_types=strict_types,
              _depth=_depth + 1)
    if a is b:
        return True, ""
    if _depth > 50:
        return False, "max depth"
    if strict_types and type(a) is not type(b):
        return False, f"type {type(a).__name__} != {type(b).__name__}"
    if a is None or b is None:
        return False, f"None vs {type(b if a is None else a).__name__}"

    # numeric scalars
    na, nb = _num(a), _num(b)
    if na is not None and nb is not None:
        return (True, "") if _close(na, nb, rtol, atol) else (False, f"{na!r} != {nb!r}")
    try:
        import numpy as np
        if isinstance(a, np.bool_):
            a = bool(a)
        if isinstance(b, np.bool_):
            b = bool(b)
    except ImportError:  # pragma: no cover
        np = None
    if isinstance(a, bool) or isinstance(b, bool):
        if isinstance(a, bool) and isinstance(b, bool):
            return (a == b, "" if a == b else f"{a} != {b}")
        if na is not None or nb is not None:
            # bool vs number: never equal (W1-02: 0 == False made is_directed look like
            # number_of_selfloops on undirected graphs)
            return False, f"bool vs number: {a!r} vs {b!r}"

    # strings and colors
    if isinstance(a, str) and isinstance(b, str):
        if a == b:
            return True, ""
        ca, cb = _to_rgba(a), _to_rgba(b)
        if ca is not None and cb is not None:
            tol = _color_tol(a, b)
            ok = all(_close(x, y, 0, tol) for x, y in zip(ca, cb))
            return ok, "" if ok else f"color {a!r} != {b!r}"
        return False, f"{a[:60]!r} != {b[:60]!r}"
    if isinstance(a, str) or isinstance(b, str):
        ca, cb = _to_rgba(a), _to_rgba(b)
        if ca is not None and cb is not None:
            # hex/name has no alpha; compare rgb, and alpha only if both carry one
            n = 4 if (len(ca) == len(cb) == 4 and not isinstance(a, str) and not isinstance(b, str)) else 3
            tol = _color_tol(a, b)
            ok = all(_close(x, y, 0, tol) for x, y in zip(ca[:n], cb[:n]))
            return ok, "" if ok else f"color {a!r} != {b!r}"
        if isinstance(a, (bytes, bytearray)) or isinstance(b, (bytes, bytearray)):
            pass
        return False, f"{type(a).__name__} vs {type(b).__name__}"

    # colormaps
    if _is_cmap(a) or _is_cmap(b):
        if not (_is_cmap(a) and _is_cmap(b)):
            return False, "colormap vs non-colormap"
        grid = np.linspace(0, 1, 64)
        ok = bool(np.allclose(a(grid), b(grid), rtol=1e-4, atol=1e-4))
        return ok, "" if ok else "colormaps differ"

    # opaque (matplotlib artists)
    if is_opaque(a) or is_opaque(b):
        ok = type(a) is type(b)
        return ok, "" if ok else f"opaque {type(a).__name__} vs {type(b).__name__}"

    # networkx graphs
    nx = sys.modules.get("networkx")
    if nx is not None and (isinstance(a, nx.Graph) or isinstance(b, nx.Graph)):
        if not (isinstance(a, nx.Graph) and isinstance(b, nx.Graph)):
            return False, "graph vs non-graph"
        if a.is_directed() != b.is_directed() or a.is_multigraph() != b.is_multigraph():
            return False, "graph kind differs"
        if set(a.nodes) != set(b.nodes):
            return False, "graph nodes differ"
        ea = {(tuple(e[:2]) if a.is_directed() else frozenset(e[:2])) for e in a.edges}
        eb = {(tuple(e[:2]) if b.is_directed() else frozenset(e[:2])) for e in b.edges}
        if ea != eb:
            return False, "graph edges differ"
        # G2: data too. Structure-only equality called every max-flow residual network (same
        # topology, different flows) and transitive_closure == metric_closure equal.
        return _graph_data_equal(a, b, kw)

    # pandas
    pd = sys.modules.get("pandas")
    if pd is not None:
        if isinstance(a, pd.DataFrame) or isinstance(b, pd.DataFrame):
            if not (isinstance(a, pd.DataFrame) and isinstance(b, pd.DataFrame)):
                return False, "DataFrame vs non-DataFrame"
            if a.shape != b.shape:
                return False, f"shape {a.shape} != {b.shape}"
            ok, why = values_equal(list(a.columns), list(b.columns), **kw)
            if not ok:
                return False, f"columns: {why}"
            if not ignore_index:
                ok, why = values_equal(list(a.index), list(b.index), **kw)
                if not ok:
                    return False, f"index: {why}"
            for i in range(a.shape[1]):
                ok, why = values_equal(a.iloc[:, i].to_numpy(), b.iloc[:, i].to_numpy(), **kw)
                if not ok:
                    return False, f"column {a.columns[i]!r}: {why}"
            return True, ""
        if isinstance(a, (pd.Series, pd.Index, pd.Categorical)) or \
                isinstance(b, (pd.Series, pd.Index, pd.Categorical)):
            if not ignore_index and isinstance(a, pd.Series) and isinstance(b, pd.Series):
                ok, why = values_equal(list(a.index), list(b.index), **kw)
                if not ok:
                    return False, f"index: {why}"
                if a.name != b.name:
                    return False, f"name {a.name!r} != {b.name!r}"
            a = list(a) if isinstance(a, pd.Categorical) else (
                a.to_numpy() if isinstance(a, (pd.Series, pd.Index)) else a)
            b = list(b) if isinstance(b, pd.Categorical) else (
                b.to_numpy() if isinstance(b, (pd.Series, pd.Index)) else b)
            return values_equal(a, b, **kw)
        if a is pd.NA or b is pd.NA or a is pd.NaT or b is pd.NaT:
            ok = (a is pd.NA or a is pd.NaT or _num(a) is not None and math.isnan(_num(a))) and \
                 (b is pd.NA or b is pd.NaT or _num(b) is not None and math.isnan(_num(b)))
            return ok, "" if ok else "NA mismatch"

    # numpy arrays / numeric sequences
    if np is not None and (isinstance(a, np.ndarray) or isinstance(b, np.ndarray)):
        try:
            aa, bb = np.asarray(a), np.asarray(b)
        except Exception:
            aa = bb = None
        if aa is None or aa.dtype.kind not in "iufcb" or bb.dtype.kind not in "iufcb":
            # non-numeric: never let asarray coerce mixed lists to str; go elementwise
            la = a.tolist() if isinstance(a, np.ndarray) else a
            lb = b.tolist() if isinstance(b, np.ndarray) else b
            if isinstance(la, (list, tuple)) and isinstance(lb, (list, tuple)):
                return values_equal(list(la), list(lb), **kw)
            if aa is None:
                return False, "array conversion failed"
        if aa.shape != bb.shape:
            if aa.size == bb.size == 1:
                return values_equal(aa.reshape(()).item(), bb.reshape(()).item(), **kw)
            return False, f"shape {aa.shape} != {bb.shape}"
        if aa.dtype.kind in "iufcb" and bb.dtype.kind in "iufcb":
            try:
                eq = np.isclose(aa.astype(complex if "c" in aa.dtype.kind + bb.dtype.kind else float),
                                bb.astype(complex if "c" in aa.dtype.kind + bb.dtype.kind else float),
                                rtol=rtol, atol=atol, equal_nan=True)
            except Exception:
                eq = aa == bb
            if bool(np.all(eq)):
                return True, ""
            idx = tuple(int(i) for i in np.argwhere(~np.asarray(eq))[0]) if aa.ndim else ()
            return False, f"arrays differ at {idx}: {aa[idx] if aa.ndim else aa!r} vs {bb[idx] if bb.ndim else bb!r}"
        return values_equal(aa.tolist(), bb.tolist(), **kw)

    # mappings
    if isinstance(a, dict) or isinstance(b, dict):
        if not (isinstance(a, dict) and isinstance(b, dict)):
            return False, "dict vs non-dict"
        if set(a) != set(b):
            return False, f"keys differ: {sorted(map(repr, set(a) ^ set(b)))[:5]}"
        for k in a:
            ok, why = values_equal(a[k], b[k], **kw)
            if not ok:
                return False, f"[{k!r}]: {why}"
        return True, ""

    # sets
    if isinstance(a, (set, frozenset)) or isinstance(b, (set, frozenset)):
        try:
            ok = set(a) == set(b)
        except Exception:
            ok = False
        return ok, "" if ok else "sets differ"

    # sequences
    seq = (list, tuple, range)
    if isinstance(a, seq) and isinstance(b, seq):
        if len(a) != len(b):
            return False, f"len {len(a)} != {len(b)}"
        for i, (x, y) in enumerate(zip(a, b)):
            ok, why = values_equal(x, y, **kw)
            if not ok:
                return False, f"[{i}]: {why}"
        return True, ""

    # functions/classes/methods: equal only if they are the same object or the same named callable.
    # (Their vars() are usually empty, so the vars() fallback below would call ANY two functions equal.)
    import types as _types
    _fn = (_types.FunctionType, _types.BuiltinFunctionType, _types.MethodType, type)
    if isinstance(a, _fn) or isinstance(b, _fn):
        if a is b:
            return True, ""
        if isinstance(a, _types.FunctionType) and isinstance(b, _types.FunctionType) and _depth < 4 and \
                _runtime_made(a) and _runtime_made(b):
            return _closures_equal(a, b, kw)      # G2: factories returning closures (transforms, matchers)
        same = (getattr(a, "__module__", None), getattr(a, "__qualname__", None)) == \
               (getattr(b, "__module__", None), getattr(b, "__qualname__", None)) and \
            getattr(a, "__qualname__", "<lambda>") != "<lambda>" and "<locals>" not in getattr(a, "__qualname__", "")
        return (True, "") if same else (False, f"callables differ: {_short(a)} vs {_short(b)}")

    # same-type objects: try ==, then vars()
    try:
        r = a == b
        if isinstance(r, bool):
            if r:
                return True, ""
            if type(a) is not type(b) or not hasattr(a, "__dict__"):
                return False, f"{_short(a)} != {_short(b)}"
    except Exception:
        pass
    if type(a) is type(b) and hasattr(a, "__dict__") and _depth < 6:
        return values_equal(vars(a), vars(b), **kw)
    return False, f"{_short(a)} != {_short(b)}"


def _graph_data_equal(a, b, kw: dict) -> tuple[bool, str]:
    """Node, edge and graph attribute dicts of two graphs with the same nodes and edges."""
    ok, why = values_equal(dict(a.graph), dict(b.graph), **kw)
    if not ok:
        return False, f"graph attributes: {why}"
    bn = dict(b.nodes(data=True))
    for n, d in a.nodes(data=True):
        ok, why = values_equal(dict(d), dict(bn[n]), **kw)
        if not ok:
            return False, f"node {n!r} data: {why}"

    def edge_data(G):
        out: dict = {}
        for e in G.edges(data=True):
            k = tuple(e[:2]) if G.is_directed() else frozenset(e[:2])
            out.setdefault(k, []).append(dict(e[2]))
        return out
    ea, eb = edge_data(a), edge_data(b)
    for k, da in ea.items():
        db = eb[k]
        if len(da) != len(db):
            return False, f"edge {tuple(k)!r} multiplicity"
        if len(da) == 1:
            ok, why = values_equal(da[0], db[0], **kw)
        else:   # multigraph: same multiset of data dicts, order-free
            left = list(db)
            ok, why = True, ""
            for x in da:
                j = next((i for i, y in enumerate(left) if values_equal(x, y, **kw)[0]), None)
                if j is None:
                    ok, why = False, "parallel edge data differ"
                    break
                left.pop(j)
        if not ok:
            return False, f"edge {tuple(k)!r} data: {why}"
    return True, ""


def _short(x: Any, n: int = 120) -> str:
    try:
        r = repr(x)
    except Exception:
        r = f"<{type(x).__name__}>"
    r = " ".join(r.split())
    return r if len(r) <= n else r[: n - 3] + "..."


# --------------------------------------------------------------------------
# Guarded execution
# --------------------------------------------------------------------------

class CallTimeout(BaseException):
    """Raised inside a call that exceeded the per-call budget."""


@dataclass
class Outcome:
    kind: str           # "ok" | "raise" | "timeout"
    value: Any = None   # return value, or exception type name
    args_after: dict | None = None
    message: str = ""


def _materialize(x: Any, limit: int = 10000) -> Any:
    if isinstance(x, (types.GeneratorType, map, filter, zip, enumerate, reversed)) or (
            hasattr(x, "__next__") and hasattr(x, "__iter__") and not isinstance(x, (str, bytes))
            and type(x).__module__ in ("builtins", "itertools")):
        return list(itertools.islice(x, limit))
    if isinstance(x, (type({}.keys()), type({}.values()), type({}.items()))):
        return list(x)
    return x


def _alarm_handler(signum, frame):
    raise CallTimeout()


def run_call(func: Callable, values: dict, per_call_timeout: float = 2.0,
             seed: int = 0) -> Outcome:
    """Call ``func`` on deep-copied ``values`` with seeding, timeout, output capture."""
    try:
        sig = inp.signature_of(func)
        vals = copy.deepcopy(values)
        args, kwargs = inp.build_call(sig, vals)
    except Exception as e:  # noqa: BLE001
        return Outcome("raise", type(e).__name__, message=f"setup: {e}")
    random.seed(seed)
    try:
        import numpy as np
        np.random.seed(seed)
    except ImportError:  # pragma: no cover
        pass
    use_alarm = (per_call_timeout and hasattr(signal, "setitimer")
                 and _in_main_thread())
    if use_alarm:
        old = signal.signal(signal.SIGALRM, _alarm_handler)
        signal.setitimer(signal.ITIMER_REAL, per_call_timeout)
    sink = io.StringIO()
    try:
        with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink), \
                _warnings_off():
            out = func(*args, **kwargs)
            out = _materialize(out)
        res = Outcome("ok", out, args_after=vals)
    except CallTimeout:
        res = Outcome("timeout")
    except RecursionError as e:
        res = Outcome("raise", type(e).__name__, message=str(e)[:200])
    except Exception as e:  # noqa: BLE001
        res = Outcome("raise", type(e).__name__, message=str(e)[:200])
    finally:
        if use_alarm:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, old)
        _close_figures()
    return res


def _in_main_thread() -> bool:
    import threading
    return threading.current_thread() is threading.main_thread()


@contextlib.contextmanager
def _warnings_off():
    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        yield


def _close_figures():
    plt = sys.modules.get("matplotlib.pyplot")
    if plt is not None:
        try:
            plt.close("all")
        except Exception:
            pass


def _trivial(x: Any) -> bool:
    """Outputs that carry almost no evidence."""
    if x is None or isinstance(x, bool) or is_opaque(x):
        return True
    try:
        if isinstance(x, (list, tuple, dict, set, str)) and len(x) == 0:
            return True
    except Exception:
        pass
    return False


def _fingerprint(x: Any) -> str:
    try:
        import numpy as np
        if isinstance(x, np.ndarray) and x.dtype.kind in "fc":
            x = np.round(x, 6)
    except ImportError:  # pragma: no cover
        pass
    return type(x).__name__ + ":" + _short(x, 400)


# --------------------------------------------------------------------------
# Verdict
# --------------------------------------------------------------------------

@dataclass
class Verdict:
    status: str
    g: str = ""
    f: str = ""
    mapping: dict | None = None          # g param -> f param of the deciding map
    n_inputs: int = 0                    # inputs actually compared under that map
    n_agree: int = 0
    n_agree_nontrivial: int = 0
    agreement_rate: float = 0.0          # n_agree / n_inputs (near-duplicate signal)
    n_both_raise: int = 0
    n_skipped: int = 0                   # outside f's domain / timeouts / nondeterministic
    n_distinct_outputs: int = 0
    n_harvested: int = 0
    n_synth: int = 0
    n_mappings_tried: int = 0
    counterexample: dict | None = None   # {input, f, g, reason, source}
    example: dict | None = None          # an agreeing input: {call, output, source}
    notes: list[str] = field(default_factory=list)
    elapsed_s: float = 0.0
    # W2-13 additions
    relation: str = ""                   # "" | "narrower_domain" | "specialization"
    fixed: dict | None = None            # specialization: f params pinned, g(x) == f(x, **fixed)
    n_g_raise: int = 0                   # tolerated inputs where g raised and f returned
    domain_gap: dict | None = None       # first such input
    construction: str = ""               # method refs: how the instance was built
    sources: dict = field(default_factory=dict)   # input source -> n compared
    # G2: agreements (non-raising) where f just returned one of its arguments unchanged: any
    # pass-through function "agrees" on those, so they are weak evidence
    n_passthrough: int = 0
    n_agree_ok: int = 0                  # agreements where f returned (not both-raise)

    def to_dict(self) -> dict:
        return asdict(self)

    def summary(self) -> str:
        s = f"{self.status}: {self.g} vs {self.f} ({self.n_agree}/{self.n_inputs} agree"
        s += f", {self.n_agree_nontrivial} non-trivial, {self.n_distinct_outputs} distinct outputs)"
        if self.relation:
            s += f" [{self.relation}{' ' + _short(self.fixed, 80) if self.fixed else ''}]"
        if self.construction:
            s += f" [{self.construction}]"
        if self.counterexample:
            ce = self.counterexample
            s += f"; counterexample on {ce['input']}: f -> {ce['f']}, g -> {ce['g']} ({ce['reason']})"
        if self.notes:
            s += "; " + "; ".join(self.notes)
        return s


@dataclass
class _MapResult:
    mapping: inp.Mapping
    fixed: dict = field(default_factory=dict)
    n_inputs: int = 0
    n_agree: int = 0
    n_nontrivial: int = 0
    n_both_raise: int = 0
    n_skipped: int = 0
    n_disagree: int = 0
    n_g_raise: int = 0
    distinct: set = field(default_factory=set)
    bools: list = field(default_factory=list)
    sources: dict = field(default_factory=dict)
    example: dict | None = None
    counterexample: dict | None = None
    domain_gap: dict | None = None
    n_passthrough: int = 0     # agreements where f's output is one of its own arguments (G2)


# Defaults shared by detect() and the lab benchmark (lab/proto/W2-13/bench.py).
LENIENT_SOURCES = ("pool", "boundary", "transplant", "synth")


def nontrivial_bools(bools: list, min_minority: float = 0.1, min_n: int = 3) -> bool:
    """Bool-valued agreements are evidence only if both values occur, the minority value
    in >= ``min_minority`` of them (W1-02's 'outputs must vary' guard)."""
    if len(bools) < min_n:
        return False
    k = sum(1 for b in bools if b)
    return min(k, len(bools) - k) >= max(1, min_minority * len(bools))


def _g_literals(g: Callable, max_n: int = 8) -> list:
    """Small constants in g's code: candidate pinned values for f's unmapped params
    (W1-02's specialization: ``g(c) == f(c, s=1)``)."""
    import ast
    src = inp._source_of(g)
    if not src:
        return []
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return []
    doc_nodes = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Module)):
            if node.body and isinstance(node.body[0], ast.Expr) and \
                    isinstance(getattr(node.body[0], "value", None), ast.Constant):
                doc_nodes.add(id(node.body[0].value))
    out: list = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and id(node) not in doc_nodes:
            v = node.value
            if isinstance(v, (bool, int, float)) or (isinstance(v, str) and 0 < len(v) <= 12):
                if not any(type(v) is type(o) and v == o for o in out):
                    out.append(v)
    return out[:max_n]


def _compatible_literal(v: Any, default: Any) -> bool:
    if default is None:
        return v is not None
    if isinstance(default, bool):
        return isinstance(v, bool) and v != default
    if isinstance(default, (int, float)):
        return isinstance(v, (int, float)) and not isinstance(v, bool) and v != default
    if isinstance(default, str):
        return isinstance(v, str) and v != default
    return False


def compare_functions(g: Callable, f: Callable, harvested: list[dict] | None = None, *,
                      max_inputs: int = 40, max_mappings: int = 6,
                      per_call_timeout: float = 2.0, budget_s: float = 60.0,
                      min_agree: int = 3, rtol: float = 1e-6, atol: float = 1e-9,
                      ignore_index: bool = True, g_label: str | None = None,
                      f_label: str | None = None,
                      extra_inputs: list[dict] | None = None,
                      pool_inputs: list[dict] | None = None, max_pool: int = 15,
                      boundary: bool = True, transplant: bool = False,
                      specialize: bool = True, max_g_raise_frac: float = 0.2,
                      min_distinct: int = 3, max_call_timeouts: int = 2) -> Verdict:
    """In-process core of the checker (no subprocess).  See module docstring.

    Input sources, in order: ``harvested`` (strict: any one-sided raise is a
    counterexample), ``pool_inputs`` (real values from library pools / the turn-start
    harvest; lenient), boundary inputs around numeric constants of f and g
    (``boundary``), transplanted library bundles (``transplant``), ``extra_inputs`` and
    synthesized inputs for f and g (lenient: f raising = outside f's domain, skipped).

    Equivalence needs no value counterexample, >= ``min_agree`` non-trivial agreements
    with >= ``min_distinct`` distinct outputs (bool outputs: both values, minority >=
    10%).  g raising where f returns on a lenient input is tolerated up to
    ``max_g_raise_frac`` of compared inputs (relation ``narrower_domain``: g
    re-implements f on part of f's domain).  If no map is equivalent, ``specialize``
    pins f's unmapped defaulted params to literals of g (relation ``specialization``).
    """
    t0 = time.monotonic()
    v = Verdict(INCONCLUSIVE, g=g_label or _label(g), f=f_label or _label(f))
    try:
        g_sig, f_sig = inp.signature_of(g), inp.signature_of(f)
    except (TypeError, ValueError) as e:
        v.notes.append(f"no signature: {e}")
        return v
    mappings = inp.candidate_mappings(g, f, max_mappings=max_mappings)
    v.n_mappings_tried = len(mappings)
    if not mappings:
        v.notes.append("no argument mapping between g and f")
        v.elapsed_s = time.monotonic() - t0
        return v

    harvested = list(harvested or [])[:max_inputs]
    pools = list(pool_inputs or [])[:max_pool]
    bnd = inp.boundary_inputs(f, also=(g,)) if boundary else []
    tpl = inp.transplant_inputs(f, max_n=6) if transplant else []
    synth_f = (list(extra_inputs or []) + inp.synthesize(f, max_inputs=max_inputs))
    synth_g = inp.synthesize(g, max_inputs=max_inputs // 2)
    v.n_harvested = len(harvested) + len(pools)
    v.n_synth = len(synth_f) + len(synth_g) + len(bnd) + len(tpl)
    cap = max_inputs + len(harvested) + len(pools) + len(bnd) + len(tpl)

    # f outputs cached by input key (f's behavior does not depend on the map).
    f_cache: dict[str, tuple[Outcome, bool]] = {}

    def f_out(key: str, x: dict) -> tuple[Outcome, bool]:
        if key not in f_cache:
            o1 = run_call(f, x, per_call_timeout)
            det = True
            if o1.kind == "ok" and len(f_cache) < 3:   # cheap nondeterminism probe
                o2 = run_call(f, x, per_call_timeout, seed=0)
                det = o2.kind == "ok" and values_equal(o1.value, o2.value, rtol, atol)[0]
            f_cache[key] = (o1, det)
        return f_cache[key]

    f_name = getattr(f, "__name__", "f")
    state = {"nondet": False, "timed_out": False, "n_call_timeouts": 0}

    def run_map(m: inp.Mapping, fixed: dict) -> _MapResult:
        r = _MapResult(m, dict(fixed))
        candidates: list[tuple[dict, str]] = []
        candidates += [(x, "harvested") for x in harvested]
        candidates += [(x, "pool") for x in pools]
        candidates += [(x, "boundary") for x in bnd]
        candidates += [(x, "transplant") for x in tpl]
        candidates += [(x, "synth") for x in synth_f]
        for x in synth_g:
            fx = inp.inverse_translate(x, m, g_sig, f_sig)
            if fx is not None:
                candidates.append((fx, "synth"))
        seen = set()
        for fx0, source in candidates:
            if r.n_inputs >= cap:
                break
            if time.monotonic() - t0 > budget_s:
                state["timed_out"] = True
                break
            if state["n_call_timeouts"] >= max_call_timeouts:
                state["timed_out"] = True      # G2: a slow pair (plotting) must not eat the submit budget
                break
            if fixed and any(k in fx0 for k in fixed):
                continue           # the pinned params must not vary
            gx = inp.translate_input(fx0, m, g_sig, f_sig)
            if gx is None:
                continue
            fx = {**fx0, **fixed} if fixed else fx0
            dk = _input_key(fx)
            if dk in seen:
                continue
            seen.add(dk)
            fo, det = f_out(dk, fx)
            if fo.kind == "timeout" or not det:
                state["nondet"] |= not det
                state["n_call_timeouts"] += fo.kind == "timeout"
                r.n_skipped += 1
                continue
            go = run_call(g, gx, per_call_timeout)
            if go.kind == "timeout":
                state["n_call_timeouts"] += 1
                r.n_skipped += 1
                continue
            agree, reason, nontrivial = _judge(fo, go, source, rtol, atol, ignore_index, fx, gx, m)
            if agree is None:
                r.n_skipped += 1
                continue
            r.n_inputs += 1
            r.sources[source] = r.sources.get(source, 0) + 1
            if agree:
                r.n_agree += 1
                if fo.kind == "raise":
                    r.n_both_raise += 1
                else:
                    if _is_passthrough(fo.value, fx):
                        r.n_passthrough += 1
                    r.distinct.add(_fingerprint(fo.value if fo.value is not None else fo.args_after))
                    if _is_bool(fo.value):
                        r.bools.append(bool(fo.value))
                    if nontrivial or _is_bool(fo.value):
                        if nontrivial:
                            r.n_nontrivial += 1
                        if r.example is None or (r.example["source"] in ("harvested", "pool")
                                                 and source not in ("harvested", "pool")):
                            r.example = {"call": _call_str(f_name, fx), "output": _short(fo.value, 80),
                                         "source": source}
            elif (go.kind == "raise" and fo.kind == "ok" and source in LENIENT_SOURCES):
                # g rejects an input f accepts: g may just have a narrower domain
                r.n_g_raise += 1
                if r.domain_gap is None:
                    r.domain_gap = {"input": _short(fx, 200), "source": source,
                                    "f": _short(fo.value), "g": f"raises {go.value}",
                                    "reason": reason}
            else:
                r.n_disagree += 1
                if r.counterexample is None:
                    r.counterexample = {
                        "input": _short(fx, 200), "source": source,
                        "f": _short(fo.value) if fo.kind == "ok" else f"raises {fo.value}",
                        "g": _short(go.value) if go.kind == "ok" else f"raises {go.value}",
                        "reason": reason,
                    }
                # keep going: the agreement rate is useful evidence for the gate
                # (a near-duplicate that differs only on degenerate inputs).
        # too many g-only raises: g is a different function, the first one is the evidence
        if r.counterexample is None and r.n_inputs and r.n_g_raise / r.n_inputs > max_g_raise_frac:
            r.counterexample = r.domain_gap
        return r

    n_varying_params = len([p for p in f_sig.parameters.values()
                            if p.name not in ("self", "cls")])

    def evidence_ok(r: _MapResult) -> bool:
        if n_varying_params == 0:          # nullary: one call is all there is
            return r.n_nontrivial >= 1
        if r.n_nontrivial >= min_agree and len(r.distinct) >= min_distinct:
            return True
        return nontrivial_bools(r.bools, min_n=min_agree) and len(r.bools) >= max(min_agree, 5)

    def is_equiv(r: _MapResult) -> bool:
        return r.counterexample is None and evidence_ok(r)

    results = [run_map(m, {}) for m in mappings]
    winner = next((r for r in results if is_equiv(r)), None)

    # specialization: g(x) == f(x, p=literal) for an f param g has no counterpart for
    if winner is None and specialize and n_varying_params:
        lits = _g_literals(g)
        tried = 0
        for m in sorted(mappings, key=lambda m: -m.score)[:2]:
            mapped = set(m.pairs.values())
            free = [p for p in inp._plain_params(f_sig) if p.kind not in inp.VAR_KINDS
                    and p.name not in mapped and p.default is not inp._EMPTY]
            opts = [[(p.name, L) for L in lits if _compatible_literal(L, p.default)] for p in free]
            combos = [dict([c]) for o in opts for c in o]          # one pinned param at a time
            for fixed in combos[:12]:
                if time.monotonic() - t0 > budget_s:
                    break
                tried += 1
                r = run_map(m, fixed)
                results.append(r)
                if is_equiv(r):
                    winner = r
                    break
            if winner is not None:
                break
        if tried:
            v.notes.append(f"specialization tried {tried} pinnings")

    viable = [r for r in results if r.n_inputs > 0]
    base = [r for r in viable if not r.fixed]
    if winner is not None:
        status = EQUIVALENT
    elif base and all(r.counterexample is not None for r in base):
        status = NOT_EQUIVALENT
        # report the map g matched best (highest agreement), ties -> best-named map
        winner = max(base, key=lambda r: (r.n_agree / r.n_inputs, r.mapping.score))
    else:
        status = INCONCLUSIVE
        pool_ = [r for r in (viable or results) if not r.fixed] or viable or results
        winner = max(pool_, key=lambda r: (r.counterexample is None, r.n_nontrivial,
                                           r.mapping.score))
        if not viable:
            v.notes.append("no input could be run on both g and f under any argument map")
        elif winner.counterexample is None:
            if winner.n_nontrivial < min_agree and not winner.bools:
                v.notes.append(f"only {winner.n_nontrivial} non-trivial agreements (< {min_agree})")
            else:
                v.notes.append("outputs constant or too uniform across inputs")
    v.status = status
    v.mapping = dict(winner.mapping.pairs)
    v.n_inputs, v.n_agree = winner.n_inputs, winner.n_agree
    v.n_agree_nontrivial = winner.n_nontrivial + (len(winner.bools) if not winner.n_nontrivial else 0)
    v.n_both_raise = winner.n_both_raise
    v.n_skipped, v.n_distinct_outputs = winner.n_skipped, len(winner.distinct)
    v.counterexample = winner.counterexample
    v.example = winner.example
    v.n_g_raise, v.domain_gap = winner.n_g_raise, winner.domain_gap
    v.n_passthrough = winner.n_passthrough
    v.n_agree_ok = winner.n_agree - winner.n_both_raise
    v.sources = dict(winner.sources)
    v.agreement_rate = round(winner.n_agree / winner.n_inputs, 3) if winner.n_inputs else 0.0
    if status == EQUIVALENT:
        if winner.fixed:
            v.relation, v.fixed = "specialization", dict(winner.fixed)
        elif winner.n_g_raise:
            v.relation = "narrower_domain"
    if state["nondet"]:
        v.notes.append("f nondeterministic on some inputs (skipped)")
    if state["n_call_timeouts"] >= max_call_timeouts:
        v.notes.append(f"stopped after {state['n_call_timeouts']} call timeouts")
    elif state["timed_out"]:
        v.notes.append("budget exhausted")
    v.elapsed_s = round(time.monotonic() - t0, 3)
    return v


def _is_passthrough(out: Any, x: dict) -> bool:
    """f's output is (equal to) one of its argument values: an identity-like call."""
    if out is None or _trivial(out):
        return False
    for val in x.values():
        if val is out:
            return True
        try:
            if type(val) is type(out) and values_equal(val, out)[0]:
                return True
        except Exception:  # noqa: BLE001
            pass
    return False


def _input_key(x: dict) -> str:
    """Cache/dedup key for an input.  repr() truncates and numpy elides long arrays, so
    two different inputs could share a repr prefix (W2-13 found pinned params lost this
    way); hash the pickle instead."""
    import hashlib
    try:
        return hashlib.sha1(pickle.dumps(sorted(x.items(), key=lambda t: t[0]))).hexdigest()
    except Exception:
        return "|".join(f"{k}={inp._key(v)}" for k, v in sorted(x.items(), key=lambda t: t[0])) \
            + f"#{id(x)}"


def _is_bool(x: Any) -> bool:
    try:
        import numpy as np
        return isinstance(x, (bool, np.bool_))
    except ImportError:  # pragma: no cover
        return isinstance(x, bool)


def _call_str(name: str, x: dict) -> str:
    return f"{name}(" + ", ".join(f"{k}={_short(v, 40)}" for k, v in x.items()) + ")"


def _judge(fo: Outcome, go: Outcome, source: str, rtol, atol, ignore_index,
           fx: dict, gx: dict, m: inp.Mapping) -> tuple[bool | None, str, bool]:
    """(agree or None=skip, reason, nontrivial)."""
    if fo.kind == "raise" and go.kind == "raise":
        same = fo.value == go.value
        if same:
            return True, "", False
        # both reject the input with different exception types: weak signal only
        return (False, f"f raises {fo.value}, g raises {go.value}", False) \
            if source == "harvested" else (None, "", False)
    if fo.kind == "raise":
        if source == "harvested":
            return False, f"f raises {fo.value} ({fo.message[:80]}), g returns", False
        return None, "", False   # outside f's domain
    if go.kind == "raise":
        return False, f"g raises {go.value} ({go.message[:80]}), f returns", False
    ok, why = values_equal(fo.value, go.value, rtol=rtol, atol=atol, ignore_index=ignore_index)
    if not ok:
        if "uncomparable:" in why:
            return None, why, False     # e.g. closures we could not probe: no evidence either way
        return False, why, False
    if fo.value is None and go.value is None:
        # in-place functions: compare mutated arguments (f-keyed vs mapped g-keyed)
        inv = {fn: gn for gn, fn in m.pairs.items()}
        for name, val in (fo.args_after or {}).items():
            gname = inv.get(name)
            if gname is None or gname not in (go.args_after or {}):
                continue
            ok, why = values_equal(val, go.args_after[gname], rtol=rtol, atol=atol,
                                   ignore_index=ignore_index)
            if not ok:
                return False, f"argument {name!r} after call: {why}", False
        changed = any(not values_equal(fx.get(n), fo.args_after.get(n))[0]
                      for n in (fo.args_after or {}) if n in fx)
        return True, "", changed
    return True, "", not _trivial(fo.value)


# --------------------------------------------------------------------------
# Sandboxed entry point
# --------------------------------------------------------------------------

def check_equivalence(g: FuncRef | Callable, f: FuncRef | Callable,
                      harvested: list | None = None, *, sandbox: bool = True,
                      timeout: float = 60.0, **opts) -> Verdict:
    """Decide whether ``g`` duplicates ``f``.

    ``g``/``f``: :class:`FuncRef` (required when ``sandbox=True``) or callables.
    ``harvested``: f-keyed input dicts, or pickled bytes from
    ``inputs.harvest(..., raw=True)``.  ``opts`` go to :func:`compare_functions`.
    With ``sandbox=True`` the check runs in a fresh subprocess (MPLBACKEND=Agg,
    temp cwd) killed after ``timeout`` seconds -> ``inconclusive``.
    """
    opts.setdefault("use_pools", False)     # library pools: opt-in (detect() turns them on)
    if not sandbox:
        if isinstance(g, FuncRef) and isinstance(f, FuncRef):
            return compare_refs(g, f, harvested, budget_s=opts.pop("budget_s", timeout * 0.9),
                                **opts)
        opts.pop("use_pools", None)
        opts.pop("pools", None)
        gf = g.load() if isinstance(g, FuncRef) else g
        ff = f.load() if isinstance(f, FuncRef) else f
        hv = [pickle.loads(x) if isinstance(x, bytes) else x for x in (harvested or [])]
        return compare_functions(gf, ff, hv, g_label=_label(g), f_label=_label(f),
                                 budget_s=opts.pop("budget_s", timeout * 0.9), **opts)
    if not (isinstance(g, FuncRef) and isinstance(f, FuncRef)):
        raise TypeError("sandbox=True needs FuncRef for g and f")
    blobs = [x if isinstance(x, bytes) else pickle.dumps(x) for x in (harvested or [])]
    opts.setdefault("budget_s", max(1.0, timeout * 0.8))
    with tempfile.TemporaryDirectory(prefix="vern_equiv_") as td:
        req, out = os.path.join(td, "req.pkl"), os.path.join(td, "out.pkl")
        with open(req, "wb") as fh:
            pickle.dump({"g": g, "f": f, "harvested": blobs, "opts": opts, "out": out}, fh)
        paths = list(dict.fromkeys(g.sys_path + f.sys_path + [inp.PROJECT_ROOT]))
        env = dict(os.environ)
        env["MPLBACKEND"] = "Agg"
        env["PYTHONPATH"] = _rt.with_project_path(
            os.pathsep.join(paths + [env.get("PYTHONPATH", "")]).rstrip(os.pathsep))
        env["PYTHONHASHSEED"] = "0"
        t0 = time.monotonic()
        try:
            work = os.path.join(td, "cwd")
            os.makedirs(work)
            proc = subprocess.run([_rt.probe_python(), "-m", "vernacular.gate.equiv", req],
                                  env=env, cwd=work, timeout=timeout, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.PIPE)
        except subprocess.TimeoutExpired:
            return Verdict(INCONCLUSIVE, g=_label(g), f=_label(f),
                           notes=[f"sandbox timeout after {timeout}s"],
                           elapsed_s=round(time.monotonic() - t0, 3))
        if not os.path.exists(out):
            err = proc.stderr.decode(errors="replace").strip().splitlines()[-3:]
            return Verdict(INCONCLUSIVE, g=_label(g), f=_label(f),
                           notes=[f"sandbox crashed (rc={proc.returncode}): {' | '.join(err)}"],
                           elapsed_s=round(time.monotonic() - t0, 3))
        with open(out, "rb") as fh:
            d = pickle.load(fh)
    return Verdict(**d)


def check_many(pairs: list[tuple[FuncRef, FuncRef]], *, timeout: float = 45.0,
               per_pair_s: float = 8.0, sys_path: list[str] | None = None,
               harvested: dict | None = None, pools: dict | None = None,
               warm: bool = True, **opts) -> list[Verdict]:
    """Check several (g, f) pairs in ONE sandbox subprocess (one interpreter start,
    one seaborn/networkx import) under a total wall ``timeout``.

    ``warm``: run in a child forked from a warm server process that has numpy/pandas/
    matplotlib/seaborn/networkx (from ``sys_path``) imported once (see
    :func:`warm_up`); falls back to a fresh interpreter if the server is unavailable.
    Set ``VERNACULAR_WARM=0`` to disable.

    Results are written incrementally, so pairs finished before a timeout/crash keep
    their verdicts; the rest come back ``inconclusive``.  ``harvested`` maps an index
    into ``pairs`` to that pair's f-keyed inputs (dicts or pickled bytes).
    """
    out: list[Verdict] = [Verdict(INCONCLUSIVE, g=g.label(), f=f.label(), notes=["not run"])
                          for g, f in pairs]
    if not pairs:
        return out
    opts.setdefault("budget_s", per_pair_s)
    hv = {i: [x if isinstance(x, bytes) else pickle.dumps(x) for x in xs]
          for i, xs in (harvested or {}).items()}
    with tempfile.TemporaryDirectory(prefix="vern_equiv_") as td:
        req, outdir = os.path.join(td, "req.pkl"), os.path.join(td, "out")
        os.makedirs(outdir)
        work = os.path.join(td, "cwd")     # scratch cwd: probes may write files
        os.makedirs(work)
        with open(req, "wb") as fh:
            pickle.dump({"pairs": pairs, "harvested": hv, "opts": opts, "outdir": outdir,
                         "pools": pools or {}}, fh)
        paths = list(sys_path or [])
        for g, f in pairs:
            paths += g.sys_path + f.sys_path
        paths = list(dict.fromkeys(paths + [inp.PROJECT_ROOT]))
        env = dict(os.environ)
        env.update(MPLBACKEND="Agg", PYTHONHASHSEED="0", PYTHONDONTWRITEBYTECODE="1")
        env["PYTHONPATH"] = _rt.with_project_path(os.pathsep.join(paths + [env.get("PYTHONPATH", "")]).rstrip(os.pathsep))
        note = None
        rc = _run_warm(paths, req, work, timeout) if warm and _warm_enabled() else None
        if rc is None:          # cold path: fresh interpreter
            try:
                proc = subprocess.run([_rt.probe_python(), "-m", "vernacular.gate.equiv", "--many", req],
                                      env=env, cwd=work, timeout=timeout,
                                      stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
                if proc.returncode != 0:
                    err = proc.stderr.decode(errors="replace").strip().splitlines()[-2:]
                    note = f"sandbox exited rc={proc.returncode}: {' | '.join(err)}"
            except subprocess.TimeoutExpired:
                note = f"sandbox timeout after {timeout}s"
        elif rc == "timeout":
            note = f"sandbox timeout after {timeout}s"
        elif rc != 0:
            note = f"sandbox exited rc={rc} (warm fork)"
        for i in range(len(pairs)):
            fp = os.path.join(outdir, f"{i}.pkl")
            if os.path.exists(fp):
                with open(fp, "rb") as fh:
                    out[i] = Verdict(**pickle.load(fh))
            elif note:
                out[i].notes = [note]
    return out


def compare_refs(g: FuncRef, f: FuncRef, harvested: list | None = None,
                 pools: dict | None = None, use_pools: bool = True, max_variants: int = 3,
                 **opts) -> Verdict:
    """Load g and f (methods: bound to constructed instances, see :func:`load_variants`)
    and compare.  ``pools``: ``{qname: [input dicts or pickled bytes]}`` (turn-start
    harvest of the agent's code); library pools are read from disk
    (:func:`inputs.load_pool`).  An instance-method f is tried on up to
    ``max_variants`` constructions; the first equivalent one wins."""
    pools = pools or {}

    def lookup(q: str | None) -> list[dict]:
        if not q or not use_pools:
            return []
        if q in pools:
            return inp._unpickle_all(list(pools[q]), 30)
        return inp.load_pool(q, max_n=30)

    def init_pool(ref: FuncRef) -> list[dict]:
        k = ref.key()
        return lookup(k.rpartition(".")[0] + ".__init__") if k and "." in k else []

    hv = [pickle.loads(x) if isinstance(x, bytes) else x for x in (harvested or [])]
    gvars = load_variants(g, init_pool(g), max_n=1)
    if not gvars:
        return Verdict(INCONCLUSIVE, g=g.label(), f=f.label(),
                       notes=["cannot construct g's class"])
    fvars = load_variants(f, init_pool(f), max_n=max_variants)
    if not fvars:
        return Verdict(INCONCLUSIVE, g=g.label(), f=f.label(),
                       notes=["cannot construct f's class"])
    budget = float(opts.pop("budget_s", 60.0))
    t0 = time.monotonic()
    pool_in = lookup(f.key())
    best = None
    for i, (lab, ff) in enumerate(fvars):
        left = budget - (time.monotonic() - t0)
        if left <= 0.2:
            break
        v = compare_functions(gvars[0][1], ff, hv, g_label=g.label(), f_label=f.label(),
                              pool_inputs=pool_in, budget_s=left / (len(fvars) - i), **opts)
        if lab != f.label() or gvars[0][0] != g.label():
            v.construction = "; ".join(x for x in (gvars[0][0] if gvars[0][0] != g.label() else "",
                                                  lab if lab != f.label() else "") if x)
        rank = {EQUIVALENT: 2, NOT_EQUIVALENT: 1}.get(v.status, 0)
        if best is None or rank > best[0]:
            best = (rank, v)
        if v.status == EQUIVALENT:
            break
    return best[1] if best else Verdict(INCONCLUSIVE, g=g.label(), f=f.label(),
                                         notes=["budget exhausted"])


SKIP_AFTER_SLOW_PAIRS = 2


def _worker_many(req_path: str) -> None:
    with open(req_path, "rb") as fh:
        req = pickle.load(fh)
    slow: dict[str, int] = {}       # g label -> pairs of this g that stopped on call timeouts
    for i, (g, f) in enumerate(req["pairs"]):
        if slow.get(g.label(), 0) >= SKIP_AFTER_SLOW_PAIRS:
            # G2 cost: g (a plotting function, say) timed out against its earlier candidates too
            v = Verdict(INCONCLUSIVE, g=g.label(), f=f.label(),
                        notes=[f"skipped after {SKIP_AFTER_SLOW_PAIRS} timed-out pairs of this g"])
        else:
            try:
                v = compare_refs(g, f, req["harvested"].get(i, []), pools=req.get("pools"),
                                 **req["opts"])
            except BaseException as e:  # noqa: BLE001 - one bad pair must not kill the rest
                if isinstance(e, KeyboardInterrupt):
                    raise
                v = Verdict(INCONCLUSIVE, g=g.label(), f=f.label(),
                            notes=[f"error: {type(e).__name__}: {str(e)[:200]}"])
            if any(str(n).startswith("stopped after") and "call timeouts" in str(n) for n in v.notes):
                slow[g.label()] = slow.get(g.label(), 0) + 1
        tmp = os.path.join(req["outdir"], f"{i}.tmp")
        with open(tmp, "wb") as fh:
            pickle.dump(v.to_dict(), fh)
        os.replace(tmp, os.path.join(req["outdir"], f"{i}.pkl"))


def _label(x) -> str:
    if isinstance(x, FuncRef):
        return x.label()
    return f"{getattr(x, '__module__', '?')}.{getattr(x, '__qualname__', '?')}"


def _worker(req_path: str) -> None:
    with open(req_path, "rb") as fh:
        req = pickle.load(fh)
    g, f = req["g"], req["f"]
    try:
        v = compare_refs(g, f, req["harvested"], **req["opts"])
    except Exception as e:  # noqa: BLE001
        v = Verdict(INCONCLUSIVE, g=g.label(), f=f.label(),
                    notes=[f"load failed: {type(e).__name__}: {e}"])
    with open(req["out"], "wb") as fh:
        pickle.dump(v.to_dict(), fh)


# --------------------------------------------------------------------------
# Warm fork server (W2-13, for W2-14's write-time latency): one parent process per
# sys_path imports the heavy libraries once; every check runs in a child forked from
# it (fresh copy-on-write state, own temp cwd, killed at the wall timeout).
# --------------------------------------------------------------------------

WARM_PREIMPORT = ("numpy", "pandas", "matplotlib", "matplotlib.pyplot", "matplotlib.colors",
                  "seaborn", "networkx", "scipy.stats")
_SERVERS: dict[tuple, subprocess.Popen] = {}
_SERVER_LOCK = __import__("threading").Lock()


def _warm_enabled() -> bool:
    return hasattr(os, "fork") and os.environ.get("VERNACULAR_WARM", "1") != "0"


def _server_env(paths: list[str]) -> dict:
    env = dict(os.environ)
    env.update(MPLBACKEND="Agg", PYTHONHASHSEED="0", PYTHONDONTWRITEBYTECODE="1")
    env["PYTHONPATH"] = _rt.with_project_path(
        os.pathsep.join(list(paths) + [env.get("PYTHONPATH", "")]).rstrip(os.pathsep))
    return env


def warm_up(sys_path: list[str] | None = None) -> None:
    """Start (if needed) the warm server for ``sys_path`` without waiting for it."""
    if _warm_enabled():
        paths = list(dict.fromkeys(list(sys_path or []) + [inp.PROJECT_ROOT]))
        with _SERVER_LOCK:
            _server_for(paths)


def _server_for(paths: list[str]) -> subprocess.Popen | None:
    key = tuple(paths)
    srv = _SERVERS.get(key)
    if srv is not None and srv.poll() is None:
        return srv
    while len(_SERVERS) >= 2:          # at most two warm workspaces alive
        _, old = _SERVERS.popitem()
        _stop_server(old)
    import tempfile as _tf
    cwd = _tf.mkdtemp(prefix="vern_warm_")
    try:
        srv = subprocess.Popen([_rt.probe_python(), "-m", "vernacular.gate.equiv", "--serve"],
                               env=_server_env(paths), cwd=cwd, stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except OSError:
        return None
    _SERVERS[key] = srv
    return srv


def _stop_server(srv: subprocess.Popen) -> None:
    try:
        srv.stdin.close()
        srv.wait(timeout=2)
    except Exception:
        srv.kill()


def shutdown_servers() -> None:
    with _SERVER_LOCK:
        while _SERVERS:
            _stop_server(_SERVERS.popitem()[1])


__import__("atexit").register(shutdown_servers)


def _run_warm(paths: list[str], req: str, work: str, timeout: float):
    """Run ``_worker_many(req)`` in a fork of the warm server.  Returns the child's exit
    code, ``"timeout"``, or None if the server is unusable (caller falls back)."""
    import select
    with _SERVER_LOCK:
        srv = _server_for(paths)
        if srv is None:
            return None
        try:
            srv.stdin.write(f"{req}\t{float(timeout)}\t{work}\n".encode())
            srv.stdin.flush()
        except (BrokenPipeError, OSError):
            _SERVERS.pop(tuple(paths), None)
            return None
        # the server itself enforces ``timeout`` on the child; allow for its first import
        deadline = time.monotonic() + timeout + 60
        line = b""
        while time.monotonic() < deadline:
            r, _, _ = select.select([srv.stdout], [], [], max(0.1, deadline - time.monotonic()))
            if r:
                line = srv.stdout.readline()
                break
        if not line:
            _SERVERS.pop(tuple(paths), None)
            srv.kill()
            return None
        ans = line.decode().strip()
        return "timeout" if ans == "timeout" else int(ans)


def _serve() -> None:
    import importlib
    import signal as _sig
    for m in WARM_PREIMPORT:
        try:
            importlib.import_module(m)
        except BaseException:  # noqa: BLE001 - a missing library is fine
            pass
    for lib in ("seaborn", "networkx"):     # offline pools + key index, shared by forks
        if lib in sys.modules:
            inp.library_pools(lib)
            inp._pool_key_index(lib)
    out = sys.stdout
    for line in sys.stdin:
        try:
            req, to, cwd = line.rstrip("\n").split("\t")
            to = float(to)
        except ValueError:
            continue
        t_start = time.monotonic()
        pid = os.fork()
        if pid == 0:                                   # child
            rc = 0
            try:
                os.chdir(cwd)
                # modules the agent created after the server started (FileFinder caches dirs)
                importlib.invalidate_caches()
                dn = os.open(os.devnull, os.O_RDWR)
                os.dup2(dn, 0)
                os.dup2(dn, 1)
                _worker_many(req)
            except BaseException:  # noqa: BLE001
                rc = 1
            finally:
                os._exit(rc)
        ans = None
        while ans is None:
            done, status = os.waitpid(pid, os.WNOHANG)
            if done:
                ans = str(os.waitstatus_to_exitcode(status))
            elif time.monotonic() - t_start > to:
                os.kill(pid, _sig.SIGKILL)
                os.waitpid(pid, 0)
                ans = "timeout"
            else:
                time.sleep(0.02)
        out.write(ans + "\n")
        out.flush()


if __name__ == "__main__":
    os.environ.setdefault("MPLBACKEND", "Agg")
    if sys.argv[1] == "--serve":
        _serve()
    elif sys.argv[1] == "--many":
        _worker_many(sys.argv[2])
    else:
        _worker(sys.argv[1])
