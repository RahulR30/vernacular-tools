"""Input synthesis, argument mapping and harvesting."""
import pytest

pytest.importorskip("networkx")

import inspect
import os
import textwrap

import networkx as nx
import pytest

from vernacular.gate import inputs as inp
from vernacular.gate.equiv import EQUIVALENT, INCONCLUSIVE, FuncRef, check_equivalence

ROOT = inp.PROJECT_ROOT
SEABORN_SRC = os.path.join(ROOT, "repos", "seaborn")


def test_name_heuristics():
    assert inp.kinds_from_name("G") == ["graph"]
    assert inp.kinds_from_name("palette") == ["palette"]
    assert inp.kinds_from_name("n_colors") == ["posint"]
    assert "dataframe" in inp.kinds_from_name("data")
    assert inp.kinds_from_name("ax") == ["none"]
    assert inp.kinds_from_name("weights") == ["numvector"]
    assert inp.kinds_from_name("scores") == ["numvector"]


def test_numpydoc_parse():
    import seaborn.utils as su
    d = inp.parse_numpydoc_params(inspect.getdoc(su.set_hls_values))
    assert d["color"].startswith("matplotlib color") and "floats" in d["h"] and set(d) >= {"h", "l", "s"}
    kinds, opts = inp.kinds_from_doctype("{'rgb', 'hls', 'husl'}, optional")
    assert opts == ["rgb", "hls", "husl"] and "none" in kinds


def test_synthesize_is_deterministic_and_varies_every_param():
    import seaborn.palettes as sp
    a = inp.synthesize(sp.hls_palette, max_inputs=40)
    b = inp.synthesize(sp.hls_palette, max_inputs=40)
    assert [inp._key(sorted(x.items())) for x in a] == [inp._key(sorted(x.items())) for x in b]
    varied = {k for x in a for k in x}
    assert varied == {"n_colors", "h", "l", "s", "as_cmap"}


def test_synthesize_graph_and_dataframe_context():
    xs = inp.synthesize(nx.density)
    assert xs and all(isinstance(x["G"], nx.Graph) for x in xs)
    assert any(x["G"].is_directed() for x in xs)

    def group_means(data, x, by):
        return data.groupby(by)[x].mean()
    base = inp.synthesize(group_means)[0]
    assert base["x"] in inp.DF_COLUMNS and base["by"] in inp.DF_COLUMNS


def test_signature_of_unwraps_decorators():
    import functools

    def deco(fn):
        @functools.wraps(fn)
        def wrapper(*a, **k):
            return fn(*a, **k)
        return wrapper

    @deco
    def f(x, n=3):
        return x

    assert list(inp.signature_of(f).parameters) == ["x", "n"]
    assert list(inp.signature_of(nx.density).parameters) == ["G"]


def test_mapping_by_name_similarity_and_permutation():
    def f(color, prop):
        pass

    def g(amount, c):
        pass
    best = inp.candidate_mappings(g, f)[0]
    assert best.pairs == {"amount": "prop", "c": "color"}


def test_mapping_bounded_and_injective():
    def f(a, b, c, d, e):
        pass

    def g(v, w, x, y, z):
        pass
    ms = inp.candidate_mappings(g, f, max_mappings=6)
    assert 1 <= len(ms) <= 6
    for m in ms:
        assert len(set(m.pairs.values())) == len(m.pairs)


def test_translate_skips_inputs_g_cannot_express():
    def f(x, as_cmap=False):
        pass

    def g(values):
        pass
    m = inp.Mapping({"values": "x"}, 1.0)
    gs, fs = inspect.signature(g), inspect.signature(f)
    assert inp.translate_input({"x": 1}, m, gs, fs) == {"values": 1}
    assert inp.translate_input({"x": 1, "as_cmap": False}, m, gs, fs) == {"values": 1}
    assert inp.translate_input({"x": 1, "as_cmap": True}, m, gs, fs) is None


def test_harvest_from_code_driver():
    r = inp.harvest(["seaborn.palettes.husl_palette", "seaborn.utils.desaturate"],
                    {"code": "import seaborn as sns\nsns.color_palette('husl', 5)\n"
                             "sns.color_palette('deep', desat=.5)"})
    assert {"n_colors": 5} in r["seaborn.palettes.husl_palette"]
    assert len(r["seaborn.utils.desaturate"]) >= 3
    assert all(x["prop"] == 0.5 for x in r["seaborn.utils.desaturate"])


def test_harvest_from_library_tests():
    if not os.path.isdir(os.path.join(SEABORN_SRC, "tests")):
        pytest.skip("pinned seaborn source not fetched")
    r = inp.harvest(["seaborn.utils.desaturate"], {"pytest": ["tests/test_utils.py", "-k", "desat"]},
                    cwd=SEABORN_SRC)
    assert {"color": "red", "prop": 0.5} in r["seaborn.utils.desaturate"]


def test_harvest_from_networkx_doctests():
    code = inp.docstring_examples_code("networkx.classes.function", prelude="import networkx as nx")
    r = inp.harvest(["networkx.degree_histogram"], {"code": code})
    assert r["networkx.degree_histogram"]
    assert all(isinstance(x["G"], nx.Graph) for x in r["networkx.degree_histogram"])


def test_harvest_refuses_task_artifacts():
    with pytest.raises(ValueError):
        inp.harvest(["x.f"], {"pytest": [os.path.join(ROOT, "tasks", "sns_c01", "turn_1", "tests.py")]})
    with pytest.raises(ValueError):
        inp.harvest(["x.f"], {"code": "exec(open('tasks/sns_c01/turn_1/reference.py').read())"})
    with pytest.raises(ValueError):
        inp.harvest(["x.f"], {"script": "reference.py"}, cwd="/tmp")


def test_harvested_inputs_rescue_structured_domain(tmp_path):
    """f takes records shaped {'w':..,'n':..}: synthesis cannot build them (inconclusive),
    inputs harvested from the agent's own code make the verdict decisive."""
    ext = tmp_path / "ext"
    ext.mkdir()
    (ext / "__init__.py").write_text("")
    (ext / "agg.py").write_text(textwrap.dedent("""
        def total_weight(records):
            return sum(r["w"] * r.get("n", 1) for r in records)
    """))
    (tmp_path / "drive_agg.py").write_text(textwrap.dedent("""
        from ext.agg import total_weight
        total_weight([{"w": 2, "n": 3}, {"w": 1}])
        total_weight([{"w": 0.5, "n": 4}])
        total_weight([{"w": 5}, {"w": 1, "n": 2}, {"w": 3, "n": 0}])
        total_weight([])
    """))
    hv = inp.harvest(["ext.agg.total_weight"], {"script": str(tmp_path / "drive_agg.py")},
                     sys_path=[str(tmp_path)], raw=True)["ext.agg.total_weight"]
    assert len(hv) == 4
    g = FuncRef(source="def weigh(items):\n    t = 0\n    for it in items:\n"
                       "        t += it['w'] * (it['n'] if 'n' in it else 1)\n    return t\n",
                name="weigh")
    f = FuncRef(qname="ext.agg.total_weight", sys_path=[str(tmp_path)])
    assert check_equivalence(g, f, timeout=60).status == INCONCLUSIVE
    v = check_equivalence(g, f, harvested=hv, timeout=60)
    assert v.status == EQUIVALENT, v.summary()
    assert v.n_harvested == 4
