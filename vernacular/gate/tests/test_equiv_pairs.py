"""Labelled (g, f) pairs for the behavioral-equivalence checker.

label:
  dup        g is a genuine re-implementation of f (written differently)
  near       g looks like f but differs on some (possibly edge-case) input
  unrelated  g does something else
Expected verdicts: dup -> equivalent; near/unrelated -> not equivalent
(``inconclusive`` is acceptable for unrelated only when outputs are trivial).

``known`` marks pairs whose *current* outcome is a documented FP/FN (kept so the
FP/FN numbers in lab/notes/W1-12.md are reproducible; the test asserts the
documented outcome so a behavior change is noticed).

f is a qualified name of an installed seaborn/networkx function, or a source
snippet ("src:" prefix) standing in for the agent's own earlier code.
"""
from __future__ import annotations

import textwrap

import pytest

from vernacular.gate.equiv import (EQUIVALENT, INCONCLUSIVE, NOT_EQUIVALENT, FuncRef,
                                   check_equivalence)

H = "import colorsys\nimport numpy as np\nimport pandas as pd\nimport matplotlib.colors as mc\n"


def P(pid, label, f, g_src, g_name=None, known=None):
    g_src = H + textwrap.dedent(g_src)
    if g_name is None:
        g_name = [ln.split("(")[0][4:] for ln in g_src.splitlines() if ln.startswith("def ")][-1]
    return dict(id=pid, label=label, f=f, g_src=g_src, g_name=g_name, known=known)


SELF_MOVAVG = H + textwrap.dedent("""
def moving_average(values, window=3):
    arr = np.asarray(values, dtype=float)
    return np.convolve(arr, np.ones(window) / window, mode="valid")
""")
SELF_NORMALIZE = H + textwrap.dedent("""
def normalize(weights):
    total = sum(weights)
    if total == 0:
        raise ValueError("zero total")
    return [w / total for w in weights]
""")
SELF_GROUPMEAN = H + textwrap.dedent("""
def group_means(data, x, by):
    return data.groupby(by)[x].mean().to_dict()
""")

PAIRS = [
    # ------------------------------------------------------------ duplicates
    P("desaturate_colorsys", "dup", "seaborn.utils.desaturate", """
    def fade(c, amount):
        if amount < 0 or amount > 1:
            raise ValueError("bad")
        r, g, b = mc.to_rgb(c)
        hh, ll, ss = colorsys.rgb_to_hls(r, g, b)
        return colorsys.hls_to_rgb(hh, ll, ss * amount)
    """),
    P("desaturate_swapped_args", "dup", "seaborn.utils.desaturate", """
    def fade2(amount, c):
        if not 0 <= amount <= 1:
            raise ValueError("bad")
        hh, ll, ss = colorsys.rgb_to_hls(*mc.to_rgb(c))
        return colorsys.hls_to_rgb(hh, ll, ss * amount)
    """),
    P("ci_percentiles", "dup", "seaborn.utils.ci", """
    def interval(x, level=95, axis=None):
        lo = 50 - level / 2.0
        return np.nanpercentile(x, [lo, 100 - lo], axis=axis)
    """),
    P("relative_luminance_loop", "dup", "seaborn.utils.relative_luminance", """
    def luminance(color):
        arr = mc.to_rgba_array(color)
        out = []
        for row in arr:
            chans = []
            for v in row[:3]:
                chans.append(v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4)
            out.append(0.2126 * chans[0] + 0.7152 * chans[1] + 0.0722 * chans[2])
        return out[0] if len(out) == 1 else np.array(out)
    """),
    P("categorical_order_loops", "dup", "seaborn._base.categorical_order", """
    def levels(values, order=None):
        if order is not None:
            return list(order)
        if hasattr(values, "categories"):
            return [c for c in values.categories if not pd.isnull(c)]
        if isinstance(values, pd.Series) and isinstance(values.dtype, pd.CategoricalDtype):
            return [c for c in values.cat.categories if not pd.isnull(c)]
        seen = []
        for v in pd.Series(values):
            if pd.isnull(v) or v in seen:
                continue
            seen.append(v)
        s = pd.Series(values).dropna()
        if len(s) and pd.api.types.is_numeric_dtype(pd.to_numeric(s, errors="coerce").dropna()) \\
                and pd.to_numeric(s, errors="coerce").notna().all():
            seen = sorted(seen)
        return seen
    """),
    P("remove_na_listcomp", "dup", "seaborn.utils.remove_na", """
    def drop_missing(vector):
        return [v for v in vector if not pd.isnull(v)]
    """),
    P("set_hls_values_dict", "dup", "seaborn.utils.set_hls_values", """
    def with_hls(color, h=None, l=None, s=None):
        cur = dict(zip("hls", colorsys.rgb_to_hls(*mc.to_rgb(color))))
        for k, v in (("h", h), ("l", l), ("s", s)):
            if v is not None:
                cur[k] = v
        return colorsys.hls_to_rgb(cur["h"], cur["l"], cur["s"])
    """),
    P("hls_palette_loop", "dup", "seaborn.palettes.hls_palette", """
    def hue_circle(n_colors=6, h=.01, l=.6, s=.65):
        out = []
        for i in range(int(n_colors)):
            hue = (i / int(n_colors) + h) % 1
            out.append(colorsys.hls_to_rgb(hue, l, s))
        return out
    """),
    P("blend_palette_manual_interp", "dup", "seaborn.palettes.blend_palette", """
    def blend(colors, n_colors=6):
        rgb = np.array([mc.to_rgb(c) for c in colors])
        pos = np.linspace(0, 1, len(rgb))
        t = np.linspace(0, 1, int(n_colors))
        return [tuple(np.interp(ti, pos, rgb[:, k]) for k in range(3)) for ti in t]
    """),
    P("density_manual", "dup", "networkx.density", """
    def graph_density(graph):
        n = graph.number_of_nodes()
        m = graph.number_of_edges()
        if n < 2 or m == 0:
            return 0
        possible = n * (n - 1) if graph.is_directed() else n * (n - 1) / 2
        return m / possible
    """),
    P("degree_histogram_dict", "dup", "networkx.degree_histogram", """
    def degree_counts(G):
        counts = {}
        for _, d in G.degree():
            counts[d] = counts.get(d, 0) + 1
        top = max(counts) if counts else -1
        return [counts.get(i, 0) for i in range(top + 1)]
    """),
    P("self_moving_average_loop", "dup", "src:moving_average", """
    def rolling_mean(xs, k=3):
        xs = [float(v) for v in xs]
        return np.array([sum(xs[i:i + k]) / k for i in range(len(xs) - k + 1)])
    """, known="FN (strict semantics): np.convolve 'valid' swaps operands when len(values) < window, "
               "so f returns 3 values for a length-1 input and g returns []; agreement ~0.85"),
    P("self_normalize_numpy", "dup", "src:normalize", """
    def to_proportions(w):
        a = np.asarray(w, dtype=float)
        if a.sum() == 0:
            raise ValueError("zero")
        return a / a.sum()
    """),
    P("self_group_means_loop", "dup", "src:group_means", """
    def mean_by(df, column, key):
        acc = {}
        for k, v in zip(df[key], df[column]):
            if not pd.isnull(k):  # groupby drops null keys
                acc.setdefault(k, []).append(v)
        return {k: float(np.nanmean(v)) if not all(pd.isnull(v)) else float("nan")
                for k, v in acc.items()}
    """),

    # ------------------------------------------------------------ near misses
    P("desaturate_sets_not_scales", "near", "seaborn.utils.desaturate", """
    def fade(c, amount):
        hh, ll, ss = colorsys.rgb_to_hls(*mc.to_rgb(c))
        return colorsys.hls_to_rgb(hh, ll, amount)
    """),
    P("ci_percentile_not_nan_safe", "near", "seaborn.utils.ci", """
    def interval(x, level=95, axis=None):
        lo = 50 - level / 2.0
        return np.percentile(x, [lo, 100 - lo], axis=axis)
    """),
    P("categorical_order_no_sort", "near", "seaborn._base.categorical_order", """
    def levels(values, order=None):
        if order is not None:
            return list(order)
        if hasattr(values, "categories"):
            return list(values.categories)
        return [v for v in pd.Series(values).unique() if pd.notnull(v)]
    """),
    P("remove_na_self_eq", "near", "seaborn.utils.remove_na", """
    def drop_missing(vector):
        return [v for v in vector if v == v]
    """),
    P("density_ignores_direction", "near", "networkx.density", """
    def graph_density(graph):
        n = graph.number_of_nodes()
        if n < 2:
            return 0
        return 2 * graph.number_of_edges() / (n * (n - 1))
    """),
    P("degree_histogram_off_by_one", "near", "networkx.degree_histogram", """
    def degree_counts(G):
        degs = [d for _, d in G.degree()]
        return [degs.count(i) for i in range(max(degs))] if degs else []
    """),
    P("hls_palette_endpoint", "near", "seaborn.palettes.hls_palette", """
    def hue_circle(n_colors=6, h=.01, l=.6, s=.65):
        hues = (np.linspace(0, 1, int(n_colors)) + h) % 1
        return [colorsys.hls_to_rgb(x, l, s) for x in hues]
    """),
    P("relative_luminance_srgb_threshold", "near", "seaborn.utils.relative_luminance", """
    def luminance(color):
        rgb = mc.to_rgba_array(color)[:, :3]
        rgb = np.where(rgb <= .04045, rgb / 12.92, ((rgb + .055) / 1.055) ** 2.4)
        lum = rgb.dot([.2126, .7152, .0722])
        return lum.item() if lum.size == 1 else lum
    """),  # was a known FP (W1-12); W2-13's boundary inputs around 0.03928 now separate it
    P("self_moving_average_same_mode", "near", "src:moving_average", """
    def rolling_mean(xs, k=3):
        a = np.asarray(xs, dtype=float)
        return np.convolve(a, np.ones(k) / k, mode="same")
    """),
    P("self_normalize_no_zero_check", "near", "src:normalize", """
    def to_proportions(w):
        return [x / max(sum(w), 1) for x in w]
    """),

    # ------------------------------------------------------------ unrelated
    P("saturate_vs_desaturate", "unrelated", "seaborn.utils.desaturate", """
    def boost(color, prop):
        hh, ll, ss = colorsys.rgb_to_hls(*mc.to_rgb(color))
        return colorsys.hls_to_rgb(hh, ll, min(1.0, ss / max(prop, 1e-9)))
    """),
    P("mean_vs_ci", "unrelated", "seaborn.utils.ci", """
    def center(a, which=95, axis=None):
        return np.nanmean(a, axis=axis)
    """),
    P("sorted_unique_vs_remove_na", "unrelated", "seaborn.utils.remove_na", """
    def uniq(vector):
        return sorted(set(v for v in vector if not pd.isnull(v)))
    """),
    P("node_count_vs_density", "unrelated", "networkx.density", """
    def size(G):
        return G.number_of_nodes()
    """),
    P("husl_vs_hls", "unrelated", "seaborn.palettes.hls_palette", """
    def other(n_colors=6, h=.01, s=.9, l=.65):
        import seaborn
        return seaborn.husl_palette(n_colors, h=h, s=s, l=l)
    """),
    P("light_vs_dark_palette", "unrelated", "seaborn.palettes.dark_palette", """
    def other(color, n_colors=6, reverse=False):
        import seaborn
        return seaborn.light_palette(color, n_colors=n_colors, reverse=reverse)
    """),
    P("length_vs_categorical_order", "unrelated", "seaborn._base.categorical_order", """
    def count(vector, order=None):
        return len(vector)
    """),
    P("self_sum_vs_moving_average", "unrelated", "src:moving_average", """
    def total(values, window=3):
        return float(np.sum(values)) * window
    """),
]

SELF_SOURCES = {"moving_average": SELF_MOVAVG, "normalize": SELF_NORMALIZE,
                "group_means": SELF_GROUPMEAN}


def refs(pair):
    g = FuncRef(source=pair["g_src"], name=pair["g_name"], module="_cand_" + pair["id"])
    f = pair["f"]
    if f.startswith("src:"):
        name = f[4:]
        f = FuncRef(source=SELF_SOURCES[name], name=name, module="_self_" + name)
    else:
        f = FuncRef(qname=f)
    return g, f


def expected_ok(pair, status) -> bool:
    if pair["label"] == "dup":
        return status == EQUIVALENT
    return status == NOT_EQUIVALENT or (pair["label"] == "unrelated" and status == INCONCLUSIVE)


def run_pair(pair, sandbox=False):
    g, f = refs(pair)
    return check_equivalence(g, f, sandbox=sandbox, timeout=60)


@pytest.mark.parametrize("pair", PAIRS, ids=[p["id"] for p in PAIRS])
def test_pair(pair):
    v = run_pair(pair)
    ok = expected_ok(pair, v.status)
    if pair["known"]:
        # documented miss: assert it still misses (update notes if this flips)
        assert not ok, f"known miss now correct, update W1-12 notes: {v.summary()}"
    else:
        assert ok, v.summary()
    if v.status == NOT_EQUIVALENT:
        assert v.counterexample and v.counterexample["reason"]
    if v.status == EQUIVALENT:
        assert v.n_agree_nontrivial >= 3 and v.counterexample is None


@pytest.mark.parametrize("pid", ["desaturate_colorsys", "density_ignores_direction",
                                 "self_moving_average_loop"])
def test_pair_sandboxed_matches_inprocess(pid):
    pair = next(p for p in PAIRS if p["id"] == pid)
    a, b = run_pair(pair, sandbox=False), run_pair(pair, sandbox=True)
    assert a.status == b.status
    assert a.n_inputs == b.n_inputs


def test_no_unrelated_pair_is_equivalent():
    for pair in PAIRS:
        if pair["label"] == "unrelated":
            assert run_pair(pair).status != EQUIVALENT, pair["id"]
