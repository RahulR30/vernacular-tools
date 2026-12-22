"""Detector v2 (W2-13): boundary inputs, library pools, turn-start self harvest,
methods / callable objects, bool guard, specialization, narrower-domain tolerance."""
import os
import pickle
import shutil
import textwrap
import time

import pytest

from vernacular.gate import detect as D
from vernacular.gate import inputs as inp
from vernacular.gate.equiv import (EQUIVALENT, INCONCLUSIVE, NOT_EQUIVALENT, FuncRef,
                                   check_equivalence, compare_functions, compare_refs,
                                   construction_kwargs, values_equal)


def src(code, name, module=None):
    return FuncRef(source=textwrap.dedent(code), name=name,
                   module=module or f"_t_{name.replace('.', '_')}")


# ------------------------------------------------------------------ boundary inputs

def test_numeric_constants_and_boundary_inputs_hit_threshold_band():
    import seaborn.utils as su
    consts = inp.numeric_constants(su.relative_luminance)
    assert consts[0] == pytest.approx(0.03928)          # the comparison constant comes first
    xs = inp.boundary_inputs(su.relative_luminance)
    chans = [x["color"][0] for x in xs if isinstance(x["color"], tuple)]
    assert any(0.03928 < c <= 0.04045 for c in chans)   # the sRGB band W1-12 never reached


def test_boundary_inputs_from_source_ref_and_scalar_params():
    f = src("def clip(t, lo=0.0):\n    return t if t > 7.5 else lo\n", "clip").load()
    xs = inp.boundary_inputs(f)
    vals = [x.get("t") for x in xs]
    assert 7.5 in vals and any(isinstance(v, float) and 7.5 < v < 7.6 for v in vals)


def test_threshold_difference_found_only_with_boundary_inputs():
    f = src("def step(t):\n    return 1.0 if t > 0.37 else 0.0\n", "step").load()
    g = src("def step2(t):\n    return 1.0 if t > 0.38 else 0.0\n", "step2").load()
    assert compare_functions(g, f, boundary=False).status != NOT_EQUIVALENT
    assert compare_functions(g, f).status == NOT_EQUIVALENT


# ------------------------------------------------------------------ comparator

def test_bool_is_not_a_number_and_hex_is_quantized():
    assert not values_equal(0, False)[0]
    assert not values_equal(1, True)[0]
    assert values_equal(True, True)[0]
    assert values_equal("#808080", (0.5, 0.5, 0.5))[0]          # 128/255 vs .5: half a step
    assert not values_equal("#808080", (0.51, 0.5, 0.5))[0]
    assert not values_equal((0.5, 0.5, 0.5), (0.5005, 0.5, 0.5))[0]   # no hex: strict


# ------------------------------------------------------------------ verdict rules

def test_bool_outputs_count_when_both_values_occur():
    f = src("def big(t):\n    return t > 2\n", "big").load()
    g = src("def big2(t):\n    return not t <= 2\n", "big2").load()
    hv = [{"t": v} for v in (0, 1, 3, 4, 5, 2, 10)]
    v = compare_functions(g, f, hv)
    assert v.status == EQUIVALENT


def test_constant_bool_outputs_are_not_evidence():
    f = src("def huge(t):\n    return t > 1e9\n", "huge").load()
    g = src("def never(t):\n    return False\n", "never").load()
    hv = [{"t": v} for v in (0, 1, 3, 4.5, 7, 2, 10)]
    assert compare_functions(g, f, hv, boundary=False).status != EQUIVALENT
    from vernacular.gate.equiv import nontrivial_bools
    assert not nontrivial_bools([False] * 20)
    assert not nontrivial_bools([True] + [False] * 19)       # minority 5% < 10%
    assert nontrivial_bools([True] * 3 + [False] * 7)


def test_narrower_domain_is_tolerated_but_bounded():
    import seaborn.utils as su
    lum = src("""
        import matplotlib.colors as mc
        def lum(col):
            r, g, b = [x / 12.92 if x <= 0.03928 else ((x + 0.055) / 1.055) ** 2.4
                       for x in mc.to_rgb(col)]
            return 0.2126 * r + 0.7152 * g + 0.0722 * b
    """, "lum").load()
    v = compare_functions(lum, su.relative_luminance)
    assert v.status == EQUIVALENT and v.relation == "narrower_domain" and v.domain_gap
    hexonly = src("""
        import colorsys, matplotlib.colors as mc
        def sat(color):
            if not (isinstance(color, str) and color.startswith("#")):
                raise TypeError("hex only")
            h, l, s = colorsys.rgb_to_hls(*mc.to_rgb(color))
            return colorsys.hls_to_rgb(h, l, 1.0)
    """, "sat").load()
    assert compare_functions(hexonly, su.saturate).status == NOT_EQUIVALENT


def test_strict_harvested_inputs_still_count_g_raises():
    f = src("def inv(x):\n    return 1 / x if x else 0.0\n", "inv").load()
    g = src("def inv2(x):\n    return 1 / x\n", "inv2").load()
    v = compare_functions(g, f, [{"x": 0}, {"x": 2.0}, {"x": 4.0}], boundary=False)
    assert v.status == NOT_EQUIVALENT and v.counterexample["source"] == "harvested"


def test_specialization_pins_f_param_to_g_literal():
    import seaborn.utils as su
    g = src("""
        import colorsys, matplotlib.colors as mc
        def full(color):
            h, l, s = colorsys.rgb_to_hls(*mc.to_rgb(color))
            return colorsys.hls_to_rgb(h, l, 1.0)
    """, "full").load()
    v = compare_functions(g, su.set_hls_values)
    assert v.status == EQUIVALENT and v.relation == "specialization" and v.fixed == {"s": 1.0}
    assert compare_functions(g, su.set_hls_values, specialize=False).status != EQUIVALENT


# ------------------------------------------------------------------ methods / callable objects

CLS_SRC = """
class Scaler:
    def __init__(self, k):
        self.k = k
    def __call__(self, values):
        return [v * self.k for v in values]

class Fader:
    def fade(self, c, amount):
        import colorsys, matplotlib.colors as mc
        h, l, s = colorsys.rgb_to_hls(*mc.to_rgb(c))
        return colorsys.hls_to_rgb(h, l, s * amount)
"""


def test_method_g_against_function_f():
    g = FuncRef(source=CLS_SRC, name="Fader.fade", module="_cls1")
    assert check_equivalence(g, FuncRef(qname="seaborn.utils.desaturate")).status == EQUIVALENT


def test_callable_object_uses_harvested_construction_args():
    f = FuncRef(source=CLS_SRC, name="Scaler.__call__", module="_cls2",
                pool_key="ext.s.Scaler.__call__")
    g = src("def times5(xs):\n    return [5 * x for x in xs]\n", "times5")
    assert compare_refs(g, f).status != EQUIVALENT          # synthesized k is not 5
    v = compare_refs(g, f, pools={"ext.s.Scaler.__init__": [{"k": 5}]})
    assert v.status == EQUIVALENT and "k=5" in v.construction.replace(" ", "").replace("'", "")


def test_construction_kwargs_skip_failing_constructors():
    ns: dict = {}
    exec("class A:\n    def __init__(self, n):\n        assert n > 0\n        self.n = n\n", ns)
    kws = construction_kwargs(ns["A"], [{"n": -1}, {"n": 4}])
    assert {"n": 4} in kws and {"n": -1} not in kws and {} not in kws


# ------------------------------------------------------------------ pools

def test_pool_loader_and_transplant(tmp_path):
    import pandas as pd
    df = pd.DataFrame({"a": [1.0, 2.0, 3.0], "k": ["p", "q", "p"]})
    pools = {"seaborn.fake.agg": [pickle.dumps({"data": df, "x": "a", "by": "k"})],
             "seaborn.fake.other": [pickle.dumps({"data": df, "x": "a"})]}
    with open(tmp_path / "pools_seaborn.pkl", "wb") as fh:
        pickle.dump(pools, fh)
    got = inp.load_pool("seaborn.fake.agg", pool_dir=str(tmp_path))
    assert len(got) == 1 and got[0]["x"] == "a"
    assert inp.load_pool("seaborn.nope", pool_dir=str(tmp_path)) == []

    def g(data, x, by):
        return None
    tp = inp.transplant_inputs(g, libs=("seaborn",), pool_dir=str(tmp_path))
    assert tp and set(tp[0]) == {"data", "x", "by"}       # only bundles covering all required
    assert inp.library_pools("networkx", pool_dir=str(tmp_path / "missing")) == {}


def test_package_mode_harvest_and_partial_results_on_timeout():
    diag: list = []
    code = ("import seaborn.utils as u, time\nu.desaturate('red', .5)\n"
            "u.relative_luminance('blue')\ntime.sleep(60)\n")
    out = inp.harvest([], {"code": code}, packages=["seaborn"], timeout=15, diag=diag,
                      preimport=["seaborn"])
    assert {"color": "red", "prop": 0.5} in out["seaborn.utils.desaturate"]
    assert "seaborn.utils.relative_luminance" in out
    assert any("partial" in d for d in diag)


def test_package_mode_methods_drop_self():
    code = ("import networkx as nx\nG = nx.Graph()\nG.add_edge(1, 2, weight=3)\n")
    out = inp.harvest([], {"code": code}, packages=["networkx"], timeout=60)
    recs = out.get("networkx.classes.graph.Graph.add_edge", [])
    assert recs and recs[0]["u_of_edge"] == 1 and "self" not in recs[0]


# ------------------------------------------------------------------ turn-start self harvest

def _self_ws(base):
    ws = base / "ws"
    (ws / "ext").mkdir(parents=True)
    (ws / "ext" / "__init__.py").write_text("")
    (ws / "ext" / "stats.py").write_text(textwrap.dedent('''
        def group_means(data, x, by):
            return data.groupby(by)[x].mean().to_dict()

        def summarize(df, value="y", key="g"):
            """
            >>> import pandas as pd
            >>> summarize(pd.DataFrame({"y": [1.0, 2.0, 4.0], "g": ["a", "b", "a"]}))
            {'a': 2.5, 'b': 2.0}
            """
            return group_means(df, value, key)
    '''))
    marker = base / "ran_test_file"
    (ws / "ext" / "test_stats.py").write_text(f"open({str(marker)!r}, 'w').write('x')\n")
    (ws / "ext" / "tests.py").write_text(f"open({str(marker)!r}, 'w').write('x')\n")
    return ws, marker


def test_harvest_self_records_nested_ext_calls_and_never_runs_test_files(tmp_path):
    ws, marker = _self_ws(tmp_path)
    out = inp.harvest_self(str(ws), timeout=40, raw=False)
    recs = out.get("ext.stats.group_means", [])
    assert any(r.get("x") == "y" and r.get("by") == "g" and hasattr(r.get("data"), "groupby")
               for r in recs)
    assert not marker.exists()


# ------------------------------------------------------------------ detect()

@pytest.fixture(scope="module")
def ws_pair(tmp_path_factory):
    import seaborn
    base = tmp_path_factory.mktemp("ws2")
    before, after = base / "before", base / "after"
    pkg = os.path.dirname(seaborn.__file__)
    shutil.copytree(pkg, before / "seaborn", ignore=shutil.ignore_patterns("__pycache__", "tests"))
    (before / "ext").mkdir()
    (before / "ext" / "__init__.py").write_text("")
    (before / "ext" / "tools.py").write_text(textwrap.dedent("""
        class Scaler:
            def __init__(self, k=2):
                self.k = k

            def __call__(self, values):
                return [v * self.k for v in values]


        def scale_all(values):
            return Scaler(4)(values)
    """))
    shutil.copytree(before, after)
    (after / "ext" / "more.py").write_text(textwrap.dedent("""
        import colorsys
        import matplotlib.colors as mc


        class Painter:
            def fade(self, c, amount):
                \"\"\"Reduce the saturation of a color.\"\"\"
                if not 0 <= amount <= 1:
                    raise ValueError("amount")
                h, l, s = colorsys.rgb_to_hls(*mc.to_rgb(c))
                return colorsys.hls_to_rgb(h, l, s * amount)


        def quadruple(values):
            return [4 * v for v in values]
    """))
    return before, after


def test_detect_methods_and_callable_objects(ws_pair):
    before, after = ws_pair
    t0 = time.time()
    out = D.detect(before, after, ["ext.more.Painter.fade", "ext.more.quadruple"])
    dt = time.time() - t0
    assert dt < 60
    found = {(d.g_qname, d.f_qname): d for d in out}
    assert ("ext.more.Painter.fade", "seaborn.utils.desaturate") in found
    # Scaler.__call__ with k=4 (construction args from the turn-start harvest: scale_all
    # builds Scaler(4)) is what quadruple re-implements
    d = found.get(("ext.more.quadruple", "ext.tools.Scaler.__call__"))
    assert d is not None, D.last_log
    assert "4" in d.evidence.get("construction", "")
