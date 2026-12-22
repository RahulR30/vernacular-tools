"""Input generation for the Gate's behavioral-equivalence checker.

Three sources of argument sets ("inputs") for a function ``f``:

1. Harvested: real argument values that flowed into ``f`` while some driver ran
   (the library's own tests, docstring ``>>>`` examples, the agent's code/tests).
   Recorded in a subprocess with ``sys.setprofile``; see :func:`harvest`.
2. Synthesized: per-parameter value pools built from annotations, defaults,
   numpydoc parameter types in the docstring, and parameter-name heuristics
   (``data``, ``palette``, ``n_colors``, ``G``...); combined base-first, then
   one-factor-at-a-time, then seeded random combos.  See :func:`synthesize`.
3. Argument mapping between a candidate ``g`` and an existing ``f`` whose
   parameter names/orders differ: bounded, similarity-ranked injective maps
   ``g_param -> f_param``.  See :func:`candidate_mappings`.

An input is a ``dict`` keyed by the *parameter names of the function it was
made for* (``*args``/``**kwargs`` params hold a tuple/dict).  Parameters left
out take their default.  Nothing here uses call-graph / callee information
(SPEC methodology rule 1).
"""
from __future__ import annotations

import difflib
import doctest
import inspect
import itertools
import os
import pickle
import random
import re
import subprocess
import sys
import tempfile
import textwrap
from dataclasses import dataclass, field
from typing import Any, Callable

VAR_KINDS = (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
_EMPTY = inspect.Parameter.empty

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def signature_of(func: Callable) -> inspect.Signature:
    """Signature for probing.  Looks through decorators (``functools.wraps`` chains and
    networkx's ``@_dispatchable``, which may add ``backend``/``**backend_kwargs``).
    The *call* still goes to the decorated object, so decorator behavior is kept."""
    base = getattr(func, "orig_func", func)
    try:
        base = inspect.unwrap(base)
    except ValueError:
        pass
    try:
        return inspect.signature(base)
    except (TypeError, ValueError):
        return inspect.signature(func)


# --------------------------------------------------------------------------
# Value pools.  Built fresh on every call (callers deep-copy anyway).
# --------------------------------------------------------------------------

def _np():
    import numpy as np
    return np


def _pd():
    try:
        import pandas as pd
        return pd
    except ImportError:  # pragma: no cover
        return None


def _nx():
    try:
        import networkx as nx
        return nx
    except ImportError:  # pragma: no cover
        return None


DF_COLUMNS = ["x", "y", "g"]


def pool(kind: str) -> list:
    """Return a list of sample values for a semantic kind."""
    np = _np()
    pd = _pd()
    if kind == "int":
        return [3, 1, 0, 6, 10, 2]
    if kind == "posint":
        return [3, 1, 6, 10, 2]
    if kind == "float":
        return [0.5, 0.0, 1.0, 0.25, 2.5, -1.5]
    if kind == "unit":
        return [0.5, 0.25, 1.0, 0.0, 0.8]
    if kind == "percent":
        return [95, 50, 68, 99]
    if kind == "bool":
        return [False, True]
    if kind == "str":
        return ["a", "x", "", "hello world", "B"]
    if kind == "colname":
        return list(DF_COLUMNS)
    if kind == "none":
        return [None]
    if kind == "seed":
        return [0, 42]
    if kind == "axis":
        return [None, 0]
    if kind == "color":
        return ["#1f77b4", (0.2, 0.4, 0.6), "red", (1.0, 1.0, 1.0), "k", (0.9, 0.1, 0.3)]
    if kind == "colors":
        return [["#1f77b4", "#ff7f0e", "#2ca02c"], [(0.1, 0.2, 0.3), (0.9, 0.8, 0.7)],
                ["red", "blue"]]
    if kind == "palette":
        return [None, "deep", "husl", "Blues", ["#1f77b4", "#ff7f0e", "#2ca02c"],
                "muted", "viridis"]
    if kind == "vector":
        out = [np.array([3.0, 1.0, 2.0, 5.0, 4.0]),
               [1, 2, 2, 3, 7, 1],
               np.array([0.5, np.nan, 2.5, -1.0]),
               np.array([10]),
               np.arange(12, dtype=float) ** 1.5]
        if pd is not None:
            out.insert(2, pd.Series([4.0, 2.0, 8.0, 6.0], name="v"))
            out.append(pd.Series(["b", "a", "c", "a", None]))
            out.append(pd.Series([2.0, None, 1.0, "z"], dtype=object))  # real None, mixed
        out.append(["b", "a", "c", "a"])
        out += [np.zeros(3), np.array([0.1, 0.2]), np.array([-2.0, 1.0, 0.5])]
        return out
    if kind == "numvector":
        return [np.array([3.0, 1.0, 2.0, 5.0, 4.0]), [1, 2, 2, 3, 7, 1],
                np.array([0.5, np.nan, 2.5, -1.0]), np.arange(12, dtype=float) ** 1.5,
                np.array([10.0]), np.zeros(3), np.array([0.1, 0.2]),
                np.array([-2.0, 1.0, 0.5])]
    if kind == "array2d":
        return [np.arange(12, dtype=float).reshape(3, 4), np.array([[1.0, np.nan], [3.0, 4.0]])]
    if kind == "list":
        return [[3, 1, 2], ["b", "a"], [], [1.5, None, 2.5]]
    if kind == "dict":
        return [{"a": 1, "b": 2}, {}, {"x": [1, 2]}]
    if kind == "dataframe":
        if pd is None:
            return [{"x": [1.0, 2.0, 3.0], "y": [3.0, 1.0, 2.0], "g": ["a", "b", "a"]}]
        return [pd.DataFrame({"x": [1.0, 2.0, 3.0, 4.0], "y": [3.0, 1.0, 2.0, 5.0],
                              "g": ["a", "b", "a", "c"]}),
                pd.DataFrame({"x": [0.5, np.nan, 2.0], "y": [1, 2, 3], "g": ["p", "q", "p"]}),
                {"x": [1.0, 2.0], "y": [2.0, 1.0], "g": ["a", "b"]}]
    if kind == "graph":
        nx = _nx()
        if nx is None:
            return []
        g1 = nx.path_graph(5)
        g2 = nx.complete_graph(4)
        g3 = nx.DiGraph([(0, 1), (1, 2), (2, 0), (2, 3)])
        g4 = nx.Graph([(0, 1, {"weight": 2.0}), (1, 2, {"weight": 0.5}), (2, 3, {"weight": 1.0}),
                       (3, 0, {"weight": 3.0}), (0, 2, {"weight": 1.5})])
        g5 = nx.Graph()
        g5.add_nodes_from([0, 1, 2])
        g6 = nx.star_graph(4)
        # W2-13: an even cycle (bipartite, not a forest) and a disconnected graph with a
        # triangle -- without them every bool graph predicate pair agreed on the pool
        g7 = nx.cycle_graph(4)
        g8 = nx.Graph([(0, 1), (2, 3), (3, 4), (4, 2)])
        # G2: graphs that separate functions which agree on the ones above -- weighted vs
        # unweighted shortest paths (cheapest path is not the fewest-hop one), node vs edge
        # connectivity (bowtie: 1 vs 2), attribute-reading vs attribute-blind functions (node and
        # edge data), DAG-only algorithms, and approximate vs exact on a larger irregular graph
        g9 = nx.Graph([(0, 1, {"weight": 10.0}), (0, 2, {"weight": 1.0}), (2, 1, {"weight": 1.0}),
                       (1, 3, {"weight": 1.0}), (3, 4, {"weight": 4.0}), (2, 4, {"weight": 7.0})])
        g10 = nx.Graph([(0, 1), (1, 2), (2, 0), (2, 3), (3, 4), (4, 2)])
        g11 = nx.path_graph(4)
        nx.set_node_attributes(g11, {0: 0.1, 1: 0.9, 2: 0.4, 3: 0.7}, "weight")
        nx.set_node_attributes(g11, {0: 0.1, 1: 0.9, 2: 0.4, 3: 0.7}, "percolation")
        nx.set_edge_attributes(g11, {(0, 1): 3, (1, 2): 1, (2, 3): 2}, "capacity")
        g12 = nx.DiGraph([(0, 1), (1, 2), (0, 3), (3, 2), (2, 4)])
        g13 = nx.lollipop_graph(4, 3)
        g13.add_edges_from([(6, 2), (5, 0)])
        return [g1, g2, g3, g4, g6, g5, g7, g8, g9, g10, g11, g12, g13]
    if kind == "node":
        return [0, 1, 2]
    if kind == "nodes":
        return [None, [0, 1], [2]]
    if kind == "weight":
        return [None, "weight"]
    if kind == "callable":
        return [None, np.mean, np.median, len]
    if kind == "generic":
        return [np.array([3.0, 1.0, 2.0]), 3, 0.5, "a", [1, 2], None]
    raise KeyError(kind)


# (regex on lowercase param name, kinds) in priority order.  Case-sensitive "G"/"H"
# handled separately.
NAME_RULES: list[tuple[str, list[str]]] = [
    (r"^(ax|axes|fig|figure|cax|grid|facet)$", ["none"]),
    (r"^(data|df|frame|dataset|table|long_df|wide_df)$", ["dataframe", "vector"]),
    (r"^(graph|g|h|digraph|multigraph)$", ["graph"]),
    (r"^(n|n_colors|num|k|size|count|gridsize|n_boot|degree|n_levels|levels|ncol|nrow|depth|radius|window|win|span|lag|period|width_n)$|^n_|^num_|_count$",
     ["posint"]),
    (r"(palette|cmap|colormap)", ["palette"]),
    (r"^(colors|colours|color_list)$", ["colors"]),
    (r"(color|colour)|^c$", ["color"]),
    (r"^(by|groupby|group_by|group|groupby_col)$", ["colname"]),
    (r"^(which|ci|level|percentile|pct)$", ["percent"]),
    (r"^(prop|frac|fraction|p|q|alpha|ratio|desat|saturation|sat|h|l|s|light|dark|lightness|start|rot|gamma|hue|amount|tol)$",
     ["unit"]),
    (r"^(is_|has_|use_|as_|allow_|drop|keep|norm)|^(reverse|normalize|normed|sort|sorted|dropna|copy|inplace|directed|weighted|strict|fill|legend|cumulative|common_norm)$",
     ["bool"]),
    (r"^(order|hue_order|row_order|col_order|labels|names|keys|categories)$", ["none", "list"]),
    (r"^(axis)$", ["axis"]),
    (r"^(seed|random_state|rng)$", ["seed"]),
    (r"^(node|u|v|source|target|n1|n2|root|s_node|t_node)$", ["node"]),
    (r"^(nodes|nbunch|ebunch|subset)$", ["nodes"]),
    (r"^(weight|weight_key|attr)$", ["weight"]),
    (r"^(x|y|hue|col|row|var|column|units|style|x_var|y_var|xvar|yvar|varname|variable)$",
     ["numvector", "colname"]),
    (r"^(a|b|arr|array|vector|vec|values|v|series|seq|sample|samples|obs|xs|ys|z|data1|data2|vals|items|iterable|lst)$",
     ["vector"]),
    (r"^(mat|matrix|m|x2d|arr2d)$", ["array2d"]),
    (r"^(w|wts|weights|probs|freqs|scores|counts)$", ["numvector"]),
    (r"^[a-z_]*[a-z]s$", ["vector"]),  # plural noun: a collection
    (r"(func|function|callback|estimator|agg|statistic)$", ["callable"]),
    (r"^(name|label|key|prefix|suffix|text|string|title|sep|fmt|method|kind|input|mode|orient)$",
     ["str"]),
    (r"(width|height|scale|bw|cut|thresh|bins|min|max|lo|hi|low|high|eps)", ["float", "int"]),
]


def kinds_from_name(name: str) -> list[str]:
    if name in ("G", "H", "DG", "MG"):
        return ["graph"]
    low = name.lower()
    for rx, kinds in NAME_RULES:
        if re.search(rx, low):
            return kinds
    return []


_ANN_WORDS = [
    (r"dataframe", "dataframe"), (r"series", "vector"), (r"ndarray|array", "vector"),
    (r"graph", "graph"), (r"bool", "bool"), (r"\bint\b|integer", "int"),
    (r"\bfloat\b|number|real", "float"), (r"\bstr\b|string", "str"),
    (r"\blist\b|sequence|iterable|vector", "vector"), (r"\bdict\b|mapping", "dict"),
    (r"callable", "callable"), (r"none|optional", "none"),
]


def kinds_from_annotation(ann: Any) -> list[str]:
    if ann is _EMPTY or ann is None:
        return []
    text = ann if isinstance(ann, str) else getattr(ann, "__name__", None) or repr(ann)
    if not isinstance(ann, str):
        text = repr(ann) if "[" in repr(ann) or "|" in repr(ann) else text
    text = text.lower()
    out = []
    for rx, kind in _ANN_WORDS:
        if re.search(rx, text) and kind not in out:
            out.append(kind)
    # "none" alone is not informative; keep it last
    if out and out[0] == "none":
        out = out[1:] + ["none"]
    return out


_DOC_TYPE_WORDS = [
    (r"palette|colormap|cmap", "palette"), (r"sequence of colors|list of colors|colors\b", "colors"),
    (r"colou?r", "color"), (r"dataframe", "dataframe"), (r"graph", "graph"),
    (r"\bnode\b", "node"), (r"\bbool", "bool"), (r"\bint", "int"), (r"\bfloat", "float"),
    (r"\bstr\b|string", "str"), (r"series|array|vector|list|sequence|iterable", "vector"),
    (r"dict", "dict"), (r"callable|function", "callable"),
]


def parse_numpydoc_params(doc: str | None) -> dict[str, str]:
    """Map param name -> type string from a numpydoc ``Parameters`` section."""
    if not doc:
        return {}
    doc = inspect.cleandoc(doc)
    m = re.search(r"^Parameters\s*\n-{3,}\s*\n(.*?)(?:\n\s*\n[A-Z][A-Za-z ]+\n-{3,}|\Z)", doc,
                  re.S | re.M)
    if not m:
        return {}
    out: dict[str, str] = {}
    for line in m.group(1).splitlines():
        if not line or line[0].isspace():
            continue
        if " : " in line or line.rstrip().endswith(":"):
            names, _, typ = line.partition(":")
            for n in names.split(","):
                n = n.strip().lstrip("*")
                if n.isidentifier():
                    out[n] = typ.strip()
    return out


def kinds_from_doctype(typ: str) -> tuple[list[str], list]:
    """Return (kinds, literal options) for a numpydoc type string."""
    options: list = []
    m = re.search(r"\{([^}]*)\}", typ)
    if m:
        for tok in m.group(1).split(","):
            tok = tok.strip().strip("'\"")
            if not tok:
                continue
            try:
                options.append(int(tok) if tok.lstrip("-").isdigit() else float(tok))
            except ValueError:
                options.append(tok)
    low = typ.lower()
    kinds = []
    for rx, kind in _DOC_TYPE_WORDS:
        if re.search(rx, low) and kind not in kinds:
            kinds.append(kind)
    if "optional" in low or "none" in low:
        kinds.append("none")
    return kinds, options


def _perturb_default(d: Any) -> list:
    if isinstance(d, bool):
        return [d, not d]
    if isinstance(d, int):
        return [d, d + 1, 0, 2 * d + 1] if d >= 0 else [d, 0, 1]
    if isinstance(d, float):
        return [d, d / 2, min(1.0, d * 1.5 + 0.1), 0.0]
    return [d]


def _key(v: Any) -> str:
    try:
        return type(v).__name__ + ":" + repr(v)[:300]
    except Exception:
        return type(v).__name__ + ":" + str(id(v))


def _dedup(vals: list) -> list:
    seen, out = set(), []
    for v in vals:
        k = _key(v)
        if k not in seen:
            seen.add(k)
            out.append(v)
    return out


def param_pool(p: inspect.Parameter, doctype: str | None = None, max_vals: int = 12) -> list:
    """Ordered candidate values for one parameter (first = base value)."""
    vals: list = []
    has_default = p.default is not _EMPTY
    if has_default:
        vals.extend(_perturb_default(p.default))
    kinds: list[str] = []
    if doctype:
        k, options = kinds_from_doctype(doctype)
        vals.extend(options)
        kinds += k
    kinds += kinds_from_annotation(p.annotation)
    kinds += kinds_from_name(p.name)
    # If default None and no other info, None alone tells nothing: add generic.
    informative = [k for k in kinds if k != "none"]
    if not informative and not (has_default and p.default is not None):
        kinds.append("generic")
    for k in dict.fromkeys(kinds):
        try:
            vals.extend(pool(k))
        except KeyError:
            pass
    if not has_default:
        vals = [v for v in vals if v is not None] or vals
    return _dedup(vals)[:max_vals]


def synthesize(func: Callable, max_inputs: int = 40, seed: int = 0) -> list[dict]:
    """Synthesize inputs for ``func`` (dicts keyed by its param names)."""
    try:
        sig = signature_of(func)
    except (TypeError, ValueError):
        return []
    doc = parse_numpydoc_params(inspect.getdoc(func))
    params = [p for p in sig.parameters.values() if p.kind not in VAR_KINDS]
    if params and params[0].name in ("self", "cls"):
        params = params[1:]
    if not params:
        return [{}]
    pools = {p.name: param_pool(p, doc.get(p.name)) for p in params}
    # If some param is table-like, column-ish params should name its columns first.
    has_table = any(k == "dataframe" for p in params for k in kinds_from_name(p.name)
                    + kinds_from_annotation(p.annotation))
    if has_table:
        for p in params:
            if "colname" in kinds_from_name(p.name):
                pools[p.name] = _dedup(pool("colname") + pools[p.name])[:8]
    required = [p.name for p in params if p.default is _EMPTY]

    def base() -> dict:
        return {n: pools[n][0] for n in required if pools[n]}

    out: list[dict] = []
    seen: set[str] = set()

    def add(d: dict) -> None:
        k = "|".join(f"{n}={_key(v)}" for n, v in sorted(d.items()))
        if k not in seen:
            seen.add(k)
            out.append(d)

    add(base())
    # one-factor-at-a-time, round-robin over params so every param gets varied
    ofat = []
    for p in params:
        ofat.append([(p.name, v) for v in pools[p.name][1:]])
    for row in itertools.zip_longest(*ofat):
        for item in row:
            if item is None:
                continue
            d = base()
            d[item[0]] = item[1]
            add(d)
            if len(out) >= max_inputs:
                return out
    rng = random.Random(seed)
    tries = 0
    while len(out) < max_inputs and tries < max_inputs * 5:
        tries += 1
        d = base()
        for p in params:
            if pools[p.name] and (p.name in required or rng.random() < 0.5):
                d[p.name] = rng.choice(pools[p.name])
        add(d)
    return out


# --------------------------------------------------------------------------
# Argument mapping g -> f
# --------------------------------------------------------------------------

SYNONYMS = [
    {"data", "df", "frame", "dataset", "table"},
    {"x", "vector", "vec", "values", "a", "arr", "array", "v", "seq", "series", "sample",
     "samples", "obs", "vals", "items", "lst", "iterable", "data", "xs", "ys", "y", "nums",
     "numbers", "w", "weights"},
    {"n", "n_colors", "num", "count", "k", "size", "ncolors", "num_colors", "number"},
    {"k", "window", "win", "span", "size", "width", "lag", "period"},
    {"by", "key", "group", "groupby", "hue", "col", "column", "x", "y", "var", "field"},
    {"color", "c", "colour", "col", "rgb", "base_color"},
    {"palette", "colors", "cmap", "colormap", "pal", "colours"},
    {"g", "graph", "G", "H", "network", "net"},
    {"prop", "frac", "fraction", "p", "ratio", "saturation", "amount", "factor", "desat"},
    {"which", "ci", "level", "width", "percent", "pct"},
    {"order", "levels", "categories", "cats"},
    {"axis", "dim", "ax_idx"},
    {"u", "source", "src", "s", "node", "start"},
    {"v", "target", "dst", "t", "end"},
]


def name_similarity(a: str, b: str) -> float:
    if a == b:
        return 1.0
    al, bl = a.lower(), b.lower()
    if al == bl:
        return 0.95
    for grp in SYNONYMS:
        if a in grp and b in grp or al in grp and bl in grp:
            return 0.8
    return 0.6 * difflib.SequenceMatcher(None, al, bl).ratio()


@dataclass
class Mapping:
    """g param name -> f param name (g params absent here take g's default)."""
    pairs: dict[str, str]
    score: float
    note: str = ""

    def as_tuple(self):
        return tuple(sorted(self.pairs.items()))


def _plain_params(sig: inspect.Signature) -> list[inspect.Parameter]:
    ps = list(sig.parameters.values())
    if ps and ps[0].name in ("self", "cls"):
        ps = ps[1:]
    return ps


MAX_COMBOS = 4096    # cap on candidate argument maps enumerated per (g, f)


def candidate_mappings(g: Callable, f: Callable, max_mappings: int = 6,
                       per_param: int = 3) -> list[Mapping]:
    """Bounded list of injective g->f parameter maps, best first.

    Every required g param must be mapped.  Optional g params are mapped when a
    reasonably similar f param exists (else they keep g's default).  Var params
    map only to var params of the same kind.  Always includes the positional
    (order-preserving) map when arities allow.
    """
    try:
        gs, fs = signature_of(g), signature_of(f)
    except (TypeError, ValueError):
        return []
    gp, fp = _plain_params(gs), _plain_params(fs)
    gfix = [p for p in gp if p.kind not in VAR_KINDS]
    ffix = [p for p in fp if p.kind not in VAR_KINDS]
    var_pairs = {}
    for kind in VAR_KINDS:
        gv = [p for p in gp if p.kind == kind]
        fv = [p for p in fp if p.kind == kind]
        if gv and fv:
            var_pairs[gv[0].name] = fv[0].name

    n_f = len(ffix)
    choices = []
    for i, p in enumerate(gfix):
        cands = []
        for j, q in enumerate(ffix):
            s = name_similarity(p.name, q.name)
            if i == j:
                s += 0.15  # same position
            if p.default is not _EMPTY and q.default is not _EMPTY:
                try:
                    if type(p.default) is type(q.default) and p.default == q.default:
                        s += 0.2
                except Exception:
                    pass
            cands.append((s, q.name))
        cands.sort(reverse=True)
        top = cands[:per_param]
        if p.default is not _EMPTY:
            top = [c for c in top if c[0] >= 0.5] + [(0.25, None)]
        choices.append(top)
    if any(not c for c in choices) and n_f:
        return []

    results: dict[tuple, Mapping] = {}
    n_combo = 1
    for c in choices:
        n_combo *= max(1, len(c))
    if n_combo > MAX_COMBOS:
        # G2 cost: many-parameter functions (plotting APIs, ~30 params) made the full product
        # astronomically large (the submit spent its whole budget here). Use the best choice per
        # param plus every single-param deviation from it.
        best = tuple(c[0] for c in choices)
        combos = [best] + [best[:i] + (alt,) + best[i + 1:] for i, c in enumerate(choices) for alt in c[1:]]
    else:
        combos = itertools.product(*choices) if choices else [()]
    for combo in combos:
        names = [c[1] for c in combo if c[1] is not None]
        if len(set(names)) != len(names):
            continue
        pairs = {gfix[i].name: c[1] for i, c in enumerate(combo) if c[1] is not None}
        pairs.update(var_pairs)
        score = sum(c[0] for c in combo) / max(1, len(combo))
        m = Mapping(pairs, score)
        results.setdefault(m.as_tuple(), m)
    # positional map
    if len([p for p in gfix if p.default is _EMPTY]) <= n_f:
        pos = {p.name: ffix[i].name for i, p in enumerate(gfix) if i < n_f}
        pos.update(var_pairs)
        m = Mapping(pos, 0.0, "positional")
        if m.as_tuple() not in results:
            m.score = sum(name_similarity(a, b) for a, b in pos.items()) / max(1, len(pos))
            results[m.as_tuple()] = m
    ranked = sorted(results.values(), key=lambda m: (-m.score, -len(m.pairs)))
    return ranked[:max_mappings]


# --------------------------------------------------------------------------
# Building calls
# --------------------------------------------------------------------------

def build_call(sig: inspect.Signature, values: dict) -> tuple[tuple, dict]:
    """Turn a name->value dict into (args, kwargs) for ``sig``."""
    args: list = []
    kwargs: dict = {}
    for p in sig.parameters.values():
        if p.kind == p.POSITIONAL_ONLY:
            if p.name in values:
                args.append(values[p.name])
            elif p.default is not _EMPTY:
                args.append(p.default)
        elif p.kind == p.VAR_POSITIONAL:
            args.extend(values.get(p.name, ()))
        elif p.kind == p.VAR_KEYWORD:
            kwargs.update(values.get(p.name, {}))
        elif p.name in values:
            kwargs[p.name] = values[p.name]
    return tuple(args), kwargs


def translate_input(f_input: dict, mapping: Mapping, g_sig: inspect.Signature,
                    f_sig: inspect.Signature) -> dict | None:
    """Translate an f-keyed input into a g-keyed one, or None if not expressible.

    Not expressible = the input sets an f param (to a non-default value) that no
    g param maps to, or a required g param has no value.
    """
    inv = {fv: gk for gk, fv in mapping.pairs.items()}
    fparams = f_sig.parameters
    out: dict = {}
    for name, val in f_input.items():
        if name in inv:
            out[inv[name]] = val
            continue
        p = fparams.get(name)
        if p is None:
            return None
        if p.kind == p.VAR_POSITIONAL and not val or p.kind == p.VAR_KEYWORD and not val:
            continue
        if p.default is not _EMPTY:
            try:
                if val is p.default or (type(val) is type(p.default) and bool(val == p.default)):
                    continue
            except Exception:
                pass
        return None
    for gk, fname in mapping.pairs.items():
        if gk not in out:
            p = fparams.get(fname)
            if p is not None and p.default is not _EMPTY:
                out[gk] = p.default
    for p in g_sig.parameters.values():
        if p.kind in VAR_KINDS or p.name in ("self", "cls"):
            continue
        if p.default is _EMPTY and p.name not in out:
            return None
    return out


def inverse_translate(g_input: dict, mapping: Mapping, g_sig: inspect.Signature,
                      f_sig: inspect.Signature) -> dict | None:
    """g-keyed input -> f-keyed (used for inputs synthesized from g's signature)."""
    inv = Mapping({v: k for k, v in mapping.pairs.items()}, mapping.score)
    return translate_input(g_input, inv, f_sig, g_sig)


# --------------------------------------------------------------------------
# Harvesting real inputs
# --------------------------------------------------------------------------

def docstring_examples_code(module: str, prelude: str = "") -> str:
    """Concatenate all ``>>>`` examples found in a module's docstrings into a script.

    Each example is wrapped in try/except so one failure does not stop harvesting.
    """
    import importlib
    mod = importlib.import_module(module)
    finder = doctest.DocTestFinder(exclude_empty=True)
    lines = [prelude]
    for test in finder.find(mod):
        lines.append(f"# --- {test.name}")
        globs_setup = "globals().update(__import__('importlib').import_module(%r).__dict__)" % module
        lines.append(globs_setup)
        for ex in test.examples:
            src = ex.source.rstrip("\n")
            body = "\n".join("    " + ln for ln in src.splitlines())
            lines.append(f"try:\n{body}\nexcept BaseException:\n    pass")
    return "\n".join(lines)


def _resolve(qname: str):
    """Import ``a.b.f`` / ``a.b.C.m`` and return the object."""
    import importlib
    parts = qname.split(".")
    for i in range(len(parts), 0, -1):
        try:
            obj = importlib.import_module(".".join(parts[:i]))
        except ImportError:
            continue
        for attr in parts[i:]:
            obj = getattr(obj, attr)
        return obj
    raise ImportError(qname)


def _harvest_worker(req_path: str) -> None:
    with open(req_path, "rb") as fh:
        req = pickle.load(fh)
    os.environ.setdefault("MPLBACKEND", "Agg")
    import copy
    import hashlib
    codes: dict = {}
    sigs: dict = {}
    for q in req["targets"]:
        try:
            obj = _resolve(q)
            obj = inspect.unwrap(getattr(obj, "orig_func", obj))  # networkx _dispatchable
            codes[obj.__code__] = q
            sigs[q] = inspect.signature(obj)
        except Exception as e:  # unresolvable target: record nothing
            print(f"[harvest] cannot resolve {q}: {e}", file=sys.stderr)
    found: dict[str, list] = {q: [] for q in sigs}
    hashes: dict[str, set] = {q: set() for q in sigs}
    cap = req["max_per_target"]
    max_blob = req.get("max_blob", 1 << 18)
    # "packages" mode: record every function/method defined in these packages (not their
    # tests), qname = module + co_qualname.  Used by the offline library harvest.
    pkgs = tuple(req.get("packages") or ())
    pkg_codes: dict = {}          # code -> (qname, [(param, default|_EMPTY)]) or None

    def pkg_target(code, frame):
        try:
            return pkg_codes[code]
        except KeyError:
            pass
        info = None
        mod = frame.f_globals.get("__name__", "")
        qual = getattr(code, "co_qualname", code.co_name)
        if "__create_fn__" in qual and code.co_varnames[:1] == ("self",):
            # dataclass-generated __init__/__call__: name it after the instance's class
            try:
                cls = type(frame.f_locals["self"])
                mod, qual = cls.__module__, f"{cls.__qualname__}.{code.co_name}"
            except Exception:
                pass
        if (mod.split(".")[0] in pkgs and ".tests" not in mod and "conftest" not in mod
                and "<" not in qual):
            q = f"{mod}.{qual}"
            n = code.co_argcount + code.co_kwonlyargcount
            names = list(code.co_varnames[:n])
            if code.co_flags & inspect.CO_VARARGS:
                names.append(code.co_varnames[n])
                n += 1
            if code.co_flags & inspect.CO_VARKEYWORDS:
                names.append(code.co_varnames[n])
            defaults: dict = {}
            try:
                obj = _resolve(q)
                obj = inspect.unwrap(getattr(obj, "orig_func", obj))
                for p in inspect.signature(obj).parameters.values():
                    defaults[p.name] = p.default
            except Exception:
                pass
            if "." in qual and names and names[0] in ("self", "cls"):
                names = names[1:]
            info = (q, [(nm, defaults.get(nm, _EMPTY)) for nm in names])
            found.setdefault(q, [])
            hashes.setdefault(q, set())
        pkg_codes[code] = info
        return info

    skip_caller = req.get("skip_caller")

    def prof(frame, event, arg):
        if event != "call":
            return
        code = frame.f_code
        if skip_caller and frame.f_back is not None and frame.f_back.f_code.co_name == skip_caller:
            return
        q = codes.get(code)
        if q is not None:
            params = [(p.name, p.default) for p in sigs[q].parameters.values()]
        elif pkgs:
            info = pkg_target(code, frame)
            if info is None:
                return
            q, params = info
        else:
            return
        if len(found[q]) >= cap:
            return
        loc = frame.f_locals
        rec = {}
        for name, default in params:
            if name not in loc:
                continue
            v = loc[name]
            if default is not _EMPTY and v is default:
                continue
            rec[name] = v
        try:
            rec = copy.deepcopy(rec)
            blob = pickle.dumps(rec)
        except Exception:
            return
        if len(blob) > max_blob:
            return
        h = hashlib.sha1(blob).hexdigest()
        if h in hashes[q]:
            return
        hashes[q].add(h)
        found[q].append(blob)

    drv = req["driver"]
    import importlib
    for m in req.get("preimport") or ():   # heavy imports outside the (slow) profiler
        try:
            importlib.import_module(m)
        except BaseException:  # noqa: BLE001
            pass
    import signal as _signal

    def _stop(*_):
        raise KeyboardInterrupt("harvest timeout")
    try:
        _signal.signal(_signal.SIGTERM, _stop)
    except ValueError:  # not main thread
        pass
    sys.setprofile(prof)
    try:
        if "doctest_modules" in drv:
            # run every >>> example of these modules (each docstring in its own globals)
            import importlib
            for mname in drv["doctest_modules"]:
                try:
                    mod = importlib.import_module(mname)
                    tests = doctest.DocTestFinder(exclude_empty=True).find(mod)
                except BaseException:  # noqa: BLE001
                    continue
                runner = doctest.DocTestRunner(optionflags=doctest.ELLIPSIS)
                for t in tests:
                    try:
                        with open(os.devnull, "w") as dn:
                            runner.run(t, out=dn.write)
                    except BaseException:  # noqa: BLE001
                        pass
        elif "code" in drv:
            exec(compile(drv["code"], "<harvest-driver>", "exec"), {"__name__": "__main__"})
        elif "script" in drv:
            import runpy
            runpy.run_path(drv["script"], run_name="__main__")
        elif "pytest" in drv:
            import pytest
            pytest.main(list(drv["pytest"]) + ["-q", "-p", "no:cacheprovider", "-W", "ignore",
                                                  "--continue-on-collection-errors"])
    except BaseException as e:  # noqa: BLE001 - driver failure must not lose harvest
        print(f"[harvest] driver error: {type(e).__name__}: {e}", file=sys.stderr)
    finally:
        sys.setprofile(None)
    with open(req["out"], "wb") as fh:
        pickle.dump(found, fh)


TASKS_DIR = os.path.join(PROJECT_ROOT, "tasks")
FORBIDDEN_DRIVER_FILES = {"reference.py", "tests.py", "targets.json", "intended_targets.json"}


def _guard_driver(driver: dict, cwd: str | None) -> None:
    """Refuse drivers that could read hidden task artefacts (lead rule: never harvest
    from anything under tasks/; a harvested value could leak hidden-test inputs)."""
    def bad_path(p: str) -> bool:
        ap = os.path.realpath(os.path.join(cwd or os.getcwd(), p))
        return (ap == os.path.realpath(TASKS_DIR) or ap.startswith(os.path.realpath(TASKS_DIR) + os.sep)
                or os.path.basename(ap) in FORBIDDEN_DRIVER_FILES)
    paths = [cwd] if cwd else []
    if "script" in driver:
        paths.append(driver["script"])
    if "pytest" in driver:
        paths += [a.split("::")[0] for a in driver["pytest"] if not a.startswith("-")]
    for p in paths:
        if p and bad_path(p):
            raise ValueError(f"harvest driver touches forbidden path: {p}")
    if "code" in driver and re.search(r"(^|[/\\'\"])tasks[/\\]|reference\.py|\btests\.py",
                                      driver["code"]):
        raise ValueError("harvest driver code references tasks/ or hidden task files")


def harvest(targets: list[str], driver: dict, sys_path: list[str] | None = None,
            max_per_target: int = 25, timeout: float = 300, cwd: str | None = None,
            raw: bool = False, diag: list | None = None, packages: list[str] | None = None,
            max_blob: int = 1 << 18, skip_caller: str | None = None,
            preimport: list[str] | None = None) -> dict[str, list]:
    """Record real arguments passed to ``targets`` (qualified names) while ``driver`` runs.

    ``driver`` is one of ``{"code": str}``, ``{"script": path}``, ``{"pytest": [args]}``,
    ``{"doctest_modules": [module names]}``.  ``packages``: additionally record every
    function/method defined in these top-level packages (keyed ``module.co_qualname``;
    test modules excluded; ``self``/``cls`` dropped).  Inputs whose pickle exceeds
    ``max_blob`` bytes are dropped.  ``skip_caller``: ignore calls made directly from a
    frame whose function has this name (the driver's own synthetic top-level calls).
    Runs in a subprocess (MPLBACKEND=Agg).  Returns qname -> list of input dicts
    (only explicitly non-default params are kept).  Values that cannot be
    deep-copied and pickled are dropped.  On timeout every list is empty.
    ``raw=True`` returns pickled bytes per input instead (pass them straight to
    :func:`vernacular.gate.equiv.check_equivalence`, whose sandbox unpickles them
    with the workspace on ``sys.path``).  Pass a list as ``diag`` to receive the
    subprocess's stderr lines (driver errors, unresolvable targets).
    Relative paths in a pytest/script driver resolve against ``cwd``.
    """
    _guard_driver(driver, cwd)
    sys_path = list(sys_path or [])
    with tempfile.TemporaryDirectory(prefix="vern_harvest_") as td:
        req_path = os.path.join(td, "req.pkl")
        out_path = os.path.join(td, "out.pkl")
        with open(req_path, "wb") as fh:
            pickle.dump({"targets": targets, "driver": driver, "max_per_target": max_per_target,
                         "out": out_path, "packages": list(packages or []),
                         "max_blob": max_blob, "skip_caller": skip_caller,
                         "preimport": list(preimport or [])}, fh)
        env = dict(os.environ)
        env["MPLBACKEND"] = "Agg"
        env["PYTHONPATH"] = os.pathsep.join(sys_path + [PROJECT_ROOT] +
                                            [env.get("PYTHONPATH", "")]).rstrip(os.pathsep)
        from vernacular.gate.runtime import probe_python
        proc = subprocess.Popen([probe_python(), "-c",
                                 "import sys; sys.path[:0] = [p for p in __import__('os').environ"
                                 "['PYTHONPATH'].split(__import__('os').pathsep) if p]; "
                                 "from vernacular.gate.inputs import _harvest_worker; "
                                 f"_harvest_worker({req_path!r})"],
                                env=env, cwd=cwd or td, stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE)
        try:
            _, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            # ask the worker to stop and save what it has (SIGTERM -> KeyboardInterrupt)
            proc.terminate()
            try:
                _, err = proc.communicate(timeout=20)
            except subprocess.TimeoutExpired:
                proc.kill()
                _, err = proc.communicate()
            if diag is not None:
                diag.append(f"harvest timeout after {timeout}s (partial results kept)")
        if diag is not None:
            diag.extend((err or b"").decode(errors="replace").splitlines()[-50:])
        if not os.path.exists(out_path):
            return {q: [] for q in targets}
        with open(out_path, "rb") as fh:
            raw_dict = pickle.load(fh)
    # Unpickle lazily-resolvable values here; caller's process must be able to
    # import the value types (true for numpy/pandas/networkx/builtins).
    if raw:
        return raw_dict
    out: dict[str, list[dict]] = {}
    for q, blobs in raw_dict.items():
        vals = []
        for b in blobs:
            try:
                vals.append(pickle.loads(b))
            except Exception:
                pass
        out[q] = vals
    return out


# --------------------------------------------------------------------------
# Offline library pools (W2-13): real arguments harvested once per pinned
# version from the library's own doctests and upstream test suite
# (lab/proto/W2-13/harvest_lib.py).  Never from tasks/.
# --------------------------------------------------------------------------

POOL_DIR = os.environ.get("VERNACULAR_POOL_DIR") or os.path.join(PROJECT_ROOT, "lab", "proto",
                                                                  "W2-13", "data")
_POOLS: dict[str, dict] = {}          # lib -> {qname: [blob]}
_POOL_KEYS: dict[str, list] = {}      # lib -> [(frozenset(keys), qname, idx)]


def library_pools(lib: str, pool_dir: str | None = None) -> dict[str, list[bytes]]:
    """``{qname: [pickled f-keyed input dict]}`` for ``lib`` ({} if not harvested)."""
    d = pool_dir or POOL_DIR
    key = f"{d}:{lib}"
    if key not in _POOLS:
        path = os.path.join(d, f"pools_{lib}.pkl")
        try:
            with open(path, "rb") as fh:
                _POOLS[key] = pickle.load(fh)
        except (OSError, pickle.UnpicklingError, EOFError):
            _POOLS[key] = {}
    return _POOLS[key]


def qualname_of(func: Callable) -> str | None:
    """Defining ``module.qualname`` of a function (through nx ``_dispatchable``/wraps)."""
    base = getattr(func, "orig_func", func)
    try:
        base = inspect.unwrap(base)
    except ValueError:
        pass
    mod, qual = getattr(base, "__module__", None), getattr(base, "__qualname__", None)
    if not mod or not qual or "<" in qual:
        return None
    return f"{mod}.{qual}"


def _unpickle_all(blobs: list, max_n: int) -> list[dict]:
    out = []
    for b in blobs[:max_n]:
        try:
            x = pickle.loads(b) if isinstance(b, (bytes, bytearray)) else b
        except Exception:
            continue
        if isinstance(x, dict):
            out.append(x)
    return out


def load_pool(qname: str, max_n: int = 30, raw: bool = False,
              pool_dir: str | None = None) -> list:
    """Harvested library inputs for ``qname`` (f-keyed dicts; pickled bytes if ``raw``).

    ``qname`` may be the defining name (``networkx.classes.function.density``) or a
    re-export (``networkx.density``): re-exports are resolved by import when possible.
    """
    if not qname:
        return []
    lib = qname.split(".")[0]
    pools = library_pools(lib, pool_dir)
    blobs = pools.get(qname)
    if blobs is None and pools:
        try:
            q2 = qualname_of(_resolve(qname))
            blobs = pools.get(q2) if q2 else None
        except Exception:
            blobs = None
    blobs = list(blobs or [])[:max_n]
    return blobs if raw else _unpickle_all(blobs, max_n)


def build_pool_key_index(lib: str, pool_dir: str | None = None) -> int:
    """Offline: write ``pools_<lib>.keys.pkl`` = [(frozenset(param names), qname, idx)] so
    :func:`transplant_inputs` never unpickles every pooled input online (~40 s)."""
    d = pool_dir or POOL_DIR
    idx = []
    for q, blobs in library_pools(lib, pool_dir).items():
        for i, b in enumerate(blobs):
            try:
                x = pickle.loads(b)
            except Exception:
                continue
            if isinstance(x, dict) and x:
                idx.append((frozenset(x), q, i))
    with open(os.path.join(d, f"pools_{lib}.keys.pkl"), "wb") as fh:
        pickle.dump(idx, fh)
    _POOL_KEYS[f"{d}:{lib}"] = idx
    return len(idx)


def _pool_key_index(lib: str, pool_dir: str | None = None) -> list:
    d = pool_dir or POOL_DIR
    key = f"{d}:{lib}"
    if key not in _POOL_KEYS:
        try:
            with open(os.path.join(d, f"pools_{lib}.keys.pkl"), "rb") as fh:
                _POOL_KEYS[key] = pickle.load(fh)
        except (OSError, pickle.UnpicklingError, EOFError):
            # small pools (tests): index on the fly; large ones need the offline index
            pools = library_pools(lib, pool_dir)
            if sum(map(len, pools.values())) <= 500:
                build_pool_key_index(lib, pool_dir)
            else:
                _POOL_KEYS[key] = []
    return _POOL_KEYS[key]


def transplant_inputs(func: Callable, libs: tuple = ("seaborn", "networkx"), max_n: int = 8,
                      pool_dir: str | None = None) -> list[dict]:
    """Real argument sets harvested for *other* library functions whose parameter names
    cover ``func``'s required parameters (e.g. a ``(data, x, hue)`` DataFrame bundle from
    a seaborn test feeds an agent function ``g(data, x, hue)``).  Values keep their
    coherence (the ``x`` column exists in ``data``).  Lenient inputs: callers skip them
    when the function raises."""
    try:
        sig = signature_of(func)
    except (TypeError, ValueError):
        return []
    params = [p for p in _plain_params(sig) if p.kind not in VAR_KINDS]
    names = {p.name for p in params}
    req = frozenset(p.name for p in params if p.default is _EMPTY)
    if not req:
        return []
    own = qualname_of(func)
    hits: list[tuple] = []
    for lib in libs:
        for keys, q, i in _pool_key_index(lib, pool_dir):
            if q == own or not req <= keys:
                continue
            hits.append((-len(keys & names), len(keys - names), q, i, lib))
    hits.sort()
    out, seen_q, seen = [], {}, set()
    for _, _, q, i, lib in hits:
        if seen_q.get(q, 0) >= 2:      # diversity: at most 2 bundles per source function
            continue
        try:
            x = pickle.loads(library_pools(lib, pool_dir)[q][i])
        except Exception:
            continue
        x = {k: v for k, v in x.items() if k in names}
        k = "|".join(f"{n}={_key(v)}" for n, v in sorted(x.items()))
        if k in seen:
            continue
        seen.add(k)
        seen_q[q] = seen_q.get(q, 0) + 1
        out.append(x)
        if len(out) >= max_n:
            break
    return out


# --------------------------------------------------------------------------
# Boundary inputs around numeric constants in the code (W2-13)
# --------------------------------------------------------------------------

def _source_of(func: Callable) -> str | None:
    base = getattr(func, "orig_func", func)
    try:
        base = inspect.unwrap(base)
    except ValueError:
        pass
    try:
        return textwrap.dedent(inspect.getsource(base))
    except (OSError, TypeError):
        return getattr(base, "__vern_source__", None)


def numeric_constants(func: Callable, max_n: int = 6) -> list:
    """Numeric literals of ``func``'s body that look like thresholds, most relevant first:
    constants inside comparisons, then any other float not in {0, 0.5, 1}."""
    import ast
    src = _source_of(func)
    if not src:
        return []
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return []
    cmp_consts, other = [], []

    def num(n):
        if isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.USub):
            v = num(n.operand)
            return -v if v is not None else None
        if isinstance(n, ast.Constant) and isinstance(n.value, (int, float)) \
                and not isinstance(n.value, bool):
            return n.value
        return None

    for node in ast.walk(tree):
        if isinstance(node, ast.Compare):
            for sub in [node.left] + list(node.comparators):
                v = num(sub)
                if v is not None and v not in cmp_consts:
                    cmp_consts.append(v)
        else:
            v = num(node)
            if isinstance(v, float) and v not in (0.0, 0.5, 1.0) and v not in other:
                other.append(v)
    out = [c for c in cmp_consts if not (isinstance(c, int) and abs(c) <= 1)]
    out += [c for c in other if c not in out]
    return out[:max_n]


def _near(c) -> list:
    if isinstance(c, int):
        return [c - 1, c, c + 1]
    d1, d2 = max(abs(c) * 1e-3, 1e-9), max(abs(c) * 2e-2, 1e-6)
    return [c, c + d1, c - d1, c + d2, c - d2]


def _boundary_values(kinds: list[str], c) -> list:
    np = _np()
    vals = _near(c)
    fl = [float(v) for v in vals]
    k = set(kinds)
    out: list = []
    if k & {"color"}:
        out += [tuple([v] * 3) for v in fl if 0 <= v <= 1]
        out += [(v, 0.5, 0.9) for v in fl if 0 <= v <= 1][:2]
    if k & {"colors", "palette"}:
        cols = [tuple([v] * 3) for v in fl if 0 <= v <= 1]
        if cols:
            out.append(cols)
    if k & {"vector", "numvector", "list"}:
        out.append(np.array(fl + [0.25, 0.75]))
    if k & {"array2d"}:
        out.append(np.array([fl[:2], fl[-2:]]))
    if k & {"int", "posint", "percent", "seed"} and isinstance(c, int):
        out += [v for v in vals if not (k & {"posint"}) or v > 0]
    if k & {"float", "unit", "percent", "generic"} or (not out and not k & {"dataframe", "graph", "str"}):
        out += [v for v in fl if not (k & {"unit"}) or 0 <= v <= 1]
    return out


def boundary_inputs(func: Callable, also: tuple = (), max_inputs: int = 12) -> list[dict]:
    """Inputs for ``func`` that put one parameter just around a numeric constant found in
    ``func``'s code (or in the code of the functions in ``also``, e.g. the candidate g).

    Catches threshold-level differences (sRGB's 0.03928 vs 0.04045) that generic pools
    never hit.  Built on the base synthesized input; lenient (callers skip inputs the
    function raises on)."""
    consts: list = []
    for fn in (func,) + tuple(also):
        for c in numeric_constants(fn):
            if c not in consts:
                consts.append(c)
    if not consts:
        return []
    try:
        sig = signature_of(func)
    except (TypeError, ValueError):
        return []
    doc = parse_numpydoc_params(inspect.getdoc(func))
    params = [p for p in _plain_params(sig) if p.kind not in VAR_KINDS]
    if not params:
        return []
    base_inputs = synthesize(func, max_inputs=1)
    base = base_inputs[0] if base_inputs else {}
    per_param = []
    for p in params:
        kinds = []
        if doc.get(p.name):
            kinds += kinds_from_doctype(doc[p.name])[0]
        kinds += kinds_from_annotation(p.annotation) + kinds_from_name(p.name)
        if p.default is not _EMPTY and isinstance(p.default, (int, float)) \
                and not isinstance(p.default, bool):
            kinds.append("float" if isinstance(p.default, float) else "int")
        kinds = [k for k in kinds if k != "none"] or ["generic"]
        if set(kinds) <= {"dataframe", "graph", "str", "bool", "node", "nodes",
                                       "weight", "callable", "colname", "axis", "dict"}:
            continue
        vals = []
        for c in consts:
            vals += _boundary_values(kinds, c)
        per_param.append((p.name, _dedup(vals)))
    out, seen = [], set()
    for row in itertools.zip_longest(*[[(n, v) for v in vs] for n, vs in per_param]):
        for item in row:
            if item is None:
                continue
            d = dict(base)
            d[item[0]] = item[1]
            k = "|".join(f"{n}={_key(v)}" for n, v in sorted(d.items()))
            if k not in seen:
                seen.add(k)
                out.append(d)
            if len(out) >= max_inputs:
                return out
    return out


# --------------------------------------------------------------------------
# Turn-start harvest for the agent's own earlier ext/ functions (W2-13)
# --------------------------------------------------------------------------

_SELF_DRIVER = r'''
import importlib, inspect, os, sys, signal, warnings, pkgutil, doctest, io, contextlib
warnings.simplefilter("ignore")
from vernacular.gate import inputs as _inp
_ws = WS
_mods = []
for _m in pkgutil.walk_packages([os.path.join(_ws, "ext")], prefix="ext."):
    _leaf = _m.name.rsplit(".", 1)[-1]
    if _leaf.startswith("test") or _leaf.endswith("_test") or _leaf == "conftest":
        continue
    _mods.append(_m.name)
def _alarm(*a):
    raise TimeoutError()
signal.signal(signal.SIGALRM, _alarm)
_sink = io.StringIO()
def __vern_drive__(fn, x):
    sig = _inp.signature_of(fn)
    a, k = _inp.build_call(sig, x)
    return fn(*a, **k)
for _name in _mods:                       # 1. import (module-level calls are observed)
    signal.setitimer(signal.ITIMER_REAL, max(5.0, PER_CALL * 10))
    try:
        with contextlib.redirect_stdout(_sink), contextlib.redirect_stderr(_sink):
            _mod = importlib.import_module(_name)
    except BaseException:
        continue
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
    for _t in doctest.DocTestFinder(exclude_empty=True).find(_mod):   # 2. ext doctests
        signal.setitimer(signal.ITIMER_REAL, PER_CALL * 4)
        try:
            doctest.DocTestRunner().run(_t, out=_sink.write)
        except BaseException:
            pass
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
# 3. drive every ext function on synthesized + transplanted inputs; calls it makes into
#    OTHER ext functions are recorded (real, well-shaped intermediate values)
_fns = []
for _name in _mods:
    _mod = sys.modules.get(_name)
    if _mod is None:
        continue
    for _k, _v in list(vars(_mod).items()):
        if inspect.isfunction(_v) and _v.__module__ == _name and not _k.startswith("__"):
            _fns.append(_v)
for _fn in _fns:
    try:
        _xs = _inp.synthesize(_fn, max_inputs=N_SYNTH) + _inp.transplant_inputs(_fn, max_n=4)
    except Exception:
        continue
    for _x in _xs:
        signal.setitimer(signal.ITIMER_REAL, PER_CALL)
        try:
            with contextlib.redirect_stdout(_sink), contextlib.redirect_stderr(_sink):
                __vern_drive__(_fn, _x)
        except BaseException:
            pass
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
'''


SELF_PREIMPORT = ("numpy", "pandas", "matplotlib", "matplotlib.pyplot", "matplotlib.colors",
                  "scipy", "scipy.stats", "seaborn", "networkx", "vernacular.gate.inputs")


def harvest_self(ws: str, targets: list[str] | None = None, timeout: float = 15.0,
                 max_per_target: int = 15, n_synth: int = 12, per_call: float = 0.5,
                 diag: list | None = None, raw: bool = True) -> dict[str, list]:
    """Turn-start harvest of real inputs for the agent's own ``ext`` functions.

    Never runs hidden tests (nor any test file): the driver (a) imports every ``ext``
    module, (b) runs ``>>>`` examples in ext docstrings, and (c) drives every ext
    function on synthesized and library-transplanted inputs, recording the arguments
    that reach *other* ext functions (an ext helper called by an ext caller gets
    correctly shaped values).  Top-level calls made by the driver itself are not
    recorded (they are synthetic).  Returns ``{qname: [pickled input]}``.
    """
    ws = os.path.abspath(str(ws))
    code = (_SELF_DRIVER.replace("WS", repr(ws)).replace("N_SYNTH", str(int(n_synth)))
            .replace("PER_CALL", repr(float(per_call))))
    out = harvest(list(targets or []), {"code": code}, sys_path=[ws], timeout=timeout,
                  max_per_target=max_per_target, raw=True, diag=diag, packages=["ext"],
                  skip_caller="__vern_drive__", preimport=list(SELF_PREIMPORT))
    out = {q: v for q, v in out.items() if v}
    if raw:
        return out
    return {q: _unpickle_all(v, max_per_target) for q, v in out.items()}
