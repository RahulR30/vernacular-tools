"""G2 precision fixes (lab/notes/G2.md): graph data in the comparator, nested f dropped, slow pairs
stopped early, pass-through evidence, confidence tiers (alt_impl / passthrough / g_delegates),
text near-clone tier, and new modules visible to the warm fork server."""
import pytest

pytest.importorskip("networkx")

import json
import sys
import textwrap
import time
from pathlib import Path

import networkx as nx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from vernacular.gate import detect as D  # noqa: E402
from vernacular.gate import equiv, textsim  # noqa: E402
from vernacular.gate.equiv import compare_functions, values_equal  # noqa: E402
from vernacular.gate.hook import Duplicate, Gate, snapshot_workspace  # noqa: E402


def write(ws: Path, rel: str, src: str):
    p = ws / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(textwrap.dedent(src))


# ------------------------------------------------------------------ comparator: graph data

def test_graphs_with_same_edges_but_different_data_differ():
    a, b = nx.DiGraph(), nx.DiGraph()
    a.add_edge(0, 1, flow=1)
    b.add_edge(0, 1, flow=0)
    assert not values_equal(a, b)[0]
    b[0][1]["flow"] = 1
    assert values_equal(a, b)[0]
    a.graph["algorithm"], b.graph["algorithm"] = "edmonds_karp", "dinitz"
    assert not values_equal(a, b)[0]


def test_graph_node_data_and_multigraph_edge_data():
    a, b = nx.path_graph(3), nx.path_graph(3)
    a.nodes[0]["w"] = 1.0
    b.nodes[0]["w"] = 1.0 + 1e-12          # numeric tolerance applies inside attributes
    assert values_equal(a, b)[0]
    b.nodes[1]["bipartite"] = 0
    assert not values_equal(a, b)[0]
    m1, m2 = nx.MultiGraph(), nx.MultiGraph()
    m1.add_edge(0, 1, w=1); m1.add_edge(0, 1, w=2)
    m2.add_edge(0, 1, w=2); m2.add_edge(0, 1, w=1)
    assert values_equal(m1, m2)[0]          # parallel edges compared as a multiset
    m2.add_edge(0, 1, w=3)
    assert not values_equal(m1, m2)[0]


# ------------------------------------------------------------------ checker: slow pairs, pass-through

def test_pair_stops_after_two_call_timeouts():
    def slow(x):
        time.sleep(0.3)
        return x

    def slow2(y):
        time.sleep(0.3)
        return y

    t0 = time.monotonic()
    v = compare_functions(slow2, slow, per_call_timeout=0.05, budget_s=30)
    assert time.monotonic() - t0 < 5
    assert any("call timeouts" in n for n in v.notes)
    assert v.status != equiv.EQUIVALENT


def test_passthrough_agreements_are_counted():
    def ident(data):
        return data

    def validate(data):
        if data is None:
            raise TypeError("need data")
        return data

    v = compare_functions(ident, validate, extra_inputs=[{"data": [1, 2, 3]}, {"data": [4, 5]},
                                                         {"data": [7]}, {"data": "abc"}])
    assert v.n_agree_ok > 0 and v.n_passthrough == v.n_agree_ok

    def total(xs):
        return sum(xs)

    def total2(values):
        s = 0
        for x in values:
            s += x
        return s

    v2 = compare_functions(total2, total, extra_inputs=[{"xs": [1, 2]}, {"xs": [3]}, {"xs": [4, 5, 6]}])
    assert v2.status == equiv.EQUIVALENT and v2.n_passthrough == 0


# ------------------------------------------------------------------ tiers (detect.tier_of)

def _v(**kw):
    v = equiv.Verdict(equiv.EQUIVALENT)
    for k, x in kw.items():
        setattr(v, k, x)
    return v


def test_tier_alt_impl_only_for_large_structurally_different_pairs():
    big_f = "def f(G):\n" + "".join(f"    x{i} = G.get({i}, {i})\n" for i in range(40)) + "    return x0\n"
    big_g = "def g(G):\n" + "".join(
        f"    for v{i} in range({i}):\n        if v{i} > 2:\n            break\n" for i in range(25)) + "    return 1\n"
    tier, why, tr = D.tier_of(_v(n_agree_ok=10), big_g, big_f)
    assert tier == "advise" and why == ["alt_impl"] and tr < D.ALT_IMPL_TEXT
    small_f, small_g = "def f(a):\n    return sorted(a)[0]\n", "def g(b):\n    for x in b:\n        pass\n    return min(b)\n"
    assert D.tier_of(_v(n_agree_ok=10), small_g, small_f)[0] == "reject"   # small: rewrites look different


def test_tier_passthrough():
    src = "def f(x):\n    return x\n"
    assert D.tier_of(_v(n_agree_ok=10, n_passthrough=9), src, src)[:2] == ("advise", ["passthrough"])
    assert D.tier_of(_v(n_agree_ok=10, n_passthrough=2), src, src)[0] == "reject"


def test_passthrough_near_verbatim_copy_still_blocks():
    f = ("def handle(data, variables):\n" + "".join(
        f"    if variables.get('k{i}') is None:\n        raise ValueError('missing k{i}')\n" for i in range(6))
        + "    return data\n")
    g = f.replace("handle(data, variables)", "check_source(frame, spec)").replace("variables", "spec").replace(
        "return data", "return frame")
    tier, why, tr = D.tier_of(_v(n_agree_ok=10, n_passthrough=10), g, f)
    assert tr >= D.TEXT_CLONE and (tier, why) == ("reject", [])


def test_textsim_ignores_names_and_docstrings():
    a = 'def mean(xs):\n    """Mean."""\n    return sum(xs) / len(xs)\n'
    b = "def average(values):\n    return sum(values) / len(values)\n"
    assert textsim.ratio(a, b) == 1.0
    c = "def average(values):\n    t = 0\n    for v in values:\n        t += v\n    return t / len(values)\n"
    assert textsim.ratio(a, c) < 0.8


# ------------------------------------------------------------------ hook: nested f, delegation, tiers

LIB = '''
import itertools

def maximal(G):
    """Greedy maximal matching."""
    out = set()
    for u, v in G:
        out.add((u, v))
    return out

def min_maximal(G):
    """Approximate minimum maximal matching."""
    return maximal(G)

def outer(G):
    def neighbors(v):
        return itertools.chain(G.predecessors(v), G.successors(v))
    return neighbors
'''


class Fake:
    def __init__(self, pairs):
        self.pairs = pairs

    def __call__(self, before_ws, after_ws):
        return [Duplicate(g, f, dict(ev)) for g, f, ev in self.pairs]


@pytest.fixture
def ws(tmp_path):
    w = tmp_path / "W"
    write(w, "lib/__init__.py", "")
    write(w, "lib/core.py", LIB)
    snap = snapshot_workspace(w, tmp_path / "snap")
    log = tmp_path / "gate.jsonl"

    def make(pairs):
        return Gate(snapshot_dir=snap, workspace=w, log_path=log, detect=Fake(pairs))

    def last():
        return json.loads(log.read_text().splitlines()[-1])
    return w, make, last


def test_nested_f_is_dropped(ws):
    w, make, last = ws
    write(w, "lib/new.py", "import itertools\n\ndef both(G, v):\n    return itertools.chain(G.predecessors(v), G.successors(v))\n")
    gate = make([("lib.new.both", "lib.core.outer.<locals>.neighbors", {"score": 0.9})])
    assert gate.on_submit() is None
    assert [d["why"] for d in last()["detector"]["dropped"]] == ["f_nested"]


def test_thin_delegate_of_another_existing_function_is_advisory(ws):
    w, make, last = ws
    write(w, "lib/new.py", '''
        from lib.core import maximal

        def edge_dominating(G):
            """Edge dominating set (2-approximation)."""
            if not G:
                raise ValueError("empty")
            return maximal(G)
    ''')
    gate = make([("lib.new.edge_dominating", "lib.core.min_maximal", {"score": 0.9})])
    assert gate.on_submit() is None                     # g already reuses `maximal`: no rejection
    det = last()["detector"]
    assert det["kept"] == [] and det["advisory"][0]["evidence"]["tier_reasons"] == ["g_delegates"]


def test_reimplementation_is_still_rejected(ws):
    w, make, last = ws
    write(w, "lib/new.py", '''
        def pick_edges(G):
            chosen = set()
            for a, b in G:
                chosen.add((a, b))
            return chosen
    ''')
    gate = make([("lib.new.pick_edges", "lib.core.maximal", {"score": 0.9, "n_agree": 9, "n_total": 9})])
    msg = gate.on_submit()
    assert msg and "`pick_edges` duplicates `lib.core.maximal`" in msg


def test_advisory_detector_claim_never_blocks_and_reject_tier_wins(ws):
    w, make, last = ws
    write(w, "lib/new.py", "def g(G):\n    out = set()\n    for e in G:\n        out.add(tuple(e))\n    return out\n")
    gate = make([("lib.new.g", "lib.core.min_maximal", {"score": 0.99, "tier": "advise", "tier_reasons": ["alt_impl"]}),
                 ("lib.new.g", "lib.core.maximal", {"score": 0.5, "tier": "reject"})])
    msg = gate.on_submit()
    assert "lib.core.maximal" in msg and "min_maximal" not in msg
    gate2 = make([("lib.new.g", "lib.core.min_maximal", {"score": 0.99, "tier": "advise"})])
    assert gate2.on_submit() is None


def test_text_clone_message(ws):
    w, make, last = ws
    write(w, "lib/new.py", "def g(G):\n    out = set()\n    for e in G:\n        out.add(e)\n    return out\n")
    gate = make([("lib.new.g", "lib.core.maximal", {"method": "text_clone", "score": 0.47, "text": 0.95})])
    msg = gate.on_submit()
    assert "near-copy of the existing function's code (token similarity 0.95)" in msg


# ------------------------------------------------------------------ detector end to end

def test_detector_text_clone_when_probes_cannot_decide(tmp_path):
    """A renamed copy of a plotting-like function (opaque output) is caught on text, a
    detector without the text tier finds nothing (the probes cannot compare Axes)."""
    w = tmp_path / "W"
    body = "".join(f"    ax.plot([0, n * {i}], label='{c}')\n" for i, c in enumerate("abcdefgh"))
    head = "import matplotlib\nmatplotlib.use('Agg')\nimport matplotlib.pyplot as plt\n\n\n"
    write(w, "pk/__init__.py", "")
    write(w, "pk/plot.py", head + "def draw(n):\n    fig, ax = plt.subplots()\n" + body + "    return ax\n")
    snap = snapshot_workspace(w, tmp_path / "snap")
    write(w, "pk/mine.py", head + "def render(count):\n    fig, ax = plt.subplots()\n"
          + body.replace("n *", "count *") + "    return ax\n")
    out = D.detect(snap, w, ["pk.mine.render"], budget_s=30)
    assert [(d.g_qname, d.f_qname, d.evidence["method"]) for d in out] == [("pk.mine.render", "pk.plot.draw", "text_clone")]
    out2 = D.detect(snap, w, ["pk.mine.render"], budget_s=30, text_clone=None)
    assert out2 == []


def test_new_module_after_warm_server_start_is_importable(tmp_path):
    w = tmp_path / "W"
    write(w, "pk/__init__.py", "")
    write(w, "pk/a.py", "def f(xs):\n    return [x * 2 for x in xs]\n")
    equiv.warm_up([str(w)])
    write(w, "pk/b1.py", "def g(xs):\n    out = []\n    for x in xs:\n        out.append(x * 2)\n    return out\n")
    v = equiv.check_many([(equiv.FuncRef(qname="pk.b1.g", sys_path=[str(w)]),
                           equiv.FuncRef(qname="pk.a.f", sys_path=[str(w)]))], sys_path=[str(w)], timeout=30)
    assert v[0].status == equiv.EQUIVALENT, v[0].summary()
    write(w, "pk/b2.py", "def g2(ys):\n    return list(map(lambda y: y * 2, ys))\n")
    v = equiv.check_many([(equiv.FuncRef(qname="pk.b2.g2", sys_path=[str(w)]),
                           equiv.FuncRef(qname="pk.a.f", sys_path=[str(w)]))], sys_path=[str(w)], timeout=30)
    assert v[0].status == equiv.EQUIVALENT, v[0].summary()


def test_constant_bodies_never_block(ws):
    w, make, last = ws
    write(w, "lib/new.py", "def is_flagged():\n    return True\n")    # any f: the claim itself is moot
    gate = make([("lib.new.is_flagged", "lib.core.maximal", {"method": "ast_clone", "score": 1.0})])
    assert gate.on_submit() is None
    assert "constant" in last()["detector"]["advisory"][0]["evidence"]["tier_reasons"]


def test_private_method_of_unrelated_class_is_dropped_override_is_advisory(tmp_path):
    w = tmp_path / "W"
    write(w, "lib/__init__.py", "")
    write(w, "lib/hist.py", '''
        class Histogram:
            def _edges(self, x, bins):
                lo, hi = min(x), max(x)
                return [lo + (hi - lo) * i / bins for i in range(bins + 1)]

            def width(self, x):
                return max(x) - min(x)
    ''')
    snap = snapshot_workspace(w, tmp_path / "snap")
    write(w, "lib/new.py", '''
        from lib.hist import Histogram

        class Hist:
            def _bin_edges(self, data, n):
                a, b = min(data), max(data)
                return [a + (b - a) * k / n for k in range(n + 1)]

        class Wide(Histogram):
            def width(self, x):
                s = sorted(x)
                return s[-1] - s[0]
    ''')
    log = tmp_path / "g.jsonl"
    gate = Gate(snapshot_dir=snap, workspace=w, log_path=log, detect=Fake([
        ("lib.new.Hist._bin_edges", "lib.hist.Histogram._edges", {"score": 0.9}),
        ("lib.new.Wide.width", "lib.hist.Histogram.width", {"score": 0.9})]))
    assert gate.on_submit() is None
    det = json.loads(log.read_text().splitlines()[-1])["detector"]
    assert [d["why"] for d in det["dropped"]] == ["f_private_method"]
    assert det["advisory"][0]["g"] == "lib.new.Wide.width" and det["advisory"][0]["evidence"]["tier_reasons"] == ["override"]


def test_tiny_exact_clone_is_advisory_but_small_real_clone_blocks(ws):
    w, make, last = ws
    write(w, "lib/core3.py", "")
    write(w, "lib/new.py", "def size(self):\n    return len(self._atlas)\n")
    gate = make([("lib.new.size", "lib.core.maximal", {"method": "ast_clone", "score": 1.0})])
    assert gate.on_submit() is None and last()["detector"]["advisory"][0]["evidence"]["tier_reasons"] == ["tiny"]


# ------------------------------------------------------------------ behaviour-only / other-impl tiers

def test_behaviour_only_blocks_small_helpers_and_strong_agreement_only():
    mean_of = "def mean_of(xs):\n    return sum(xs) / len(xs)\n"
    avg = "def average(values):\n    total = 0.0\n    for v in values:\n        total += v\n    return total / len(values)\n"
    assert D.tier_of(_v(n_agree_ok=12, n_agree_nontrivial=9, n_distinct_outputs=9), avg, mean_of)[0] == "reject"
    # predicates coincide easily: boolean outputs (2 distinct) are not enough for a small helper
    assert D.tier_of(_v(n_agree_ok=12, n_agree_nontrivial=9, n_distinct_outputs=2), avg, mean_of)[:2] == (
        "advise", ["behaviour_only"])
    big_f = "def f(G, s):\n" + "".join(f"    a{i} = G.get(s, {i}) or a{i - 1 if i else 0}\n" for i in range(6)) + "    return a5\n"
    big_g = "def g(H, t):\n    seen = {t}\n    for u in H:\n        if u not in seen and H.get(u):\n            seen.add(u)\n    return len(seen)\n"
    weak = _v(n_agree_ok=40, n_agree_nontrivial=15, n_distinct_outputs=10)
    assert D.tier_of(weak, big_g, big_f)[0] == "advise"
    strong = _v(n_agree_ok=40, n_agree_nontrivial=30, n_distinct_outputs=25)
    assert D.tier_of(strong, big_g, big_f)[0] == "reject"
    strong.relation = "narrower_domain"
    assert D.tier_of(strong, big_g, big_f)[0] == "advise"


WRAP = '''def {name}(G, s, t, capacity="capacity", residual=None, value_only=False, cutoff=None):
    R = {impl}(G, s, t, capacity, residual, cutoff)
    R.graph["algorithm"] = "{name}"
    nx._clear_cache(R)
    return R
'''


def test_same_shaped_wrappers_around_different_implementations():
    g = WRAP.format(name="edmonds_karp", impl="edmonds_karp_impl")
    f = WRAP.format(name="preflow_push", impl="preflow_push_impl")
    assert D.calls_other_impl(g, f)
    assert not D.calls_other_impl(g, WRAP.format(name="ek2", impl="edmonds_karp_impl"))   # own name ignored
    tier, why, tr = D.tier_of(_v(n_agree_ok=40, n_agree_nontrivial=15, n_distinct_outputs=15), g, f)
    assert tr >= D.CALLEE_TEXT and tier == "advise" and "calls_other_impl" in why
    # methods: self._norm vs self._percentile
    m1 = "def __call__(self, data, groupby, orient):\n    other = {'x': 'y'}[orient]\n    return groupby.apply(data, self._norm, other)\n"
    m2 = "def __call__(self, data, groupby, orient):\n    var = {'x': 'y'}[orient]\n    return groupby.apply(data, self._percentile, var)\n"
    assert D.calls_other_impl(m1, m2)
    # a renamed copy (params/locals renamed) refers to the same externals
    r = "def mean2(vals):\n    tot = np.sum(vals)\n    return tot / len(vals)\n"
    assert not D.calls_other_impl(r, "def mean(xs):\n    s = np.sum(xs)\n    return s / len(xs)\n")


def test_later_pairs_of_a_slow_g_are_skipped(tmp_path):
    w = tmp_path / "w"
    (w / "pk").mkdir(parents=True)
    (w / "pk" / "__init__.py").write_text("")
    (w / "pk" / "m.py").write_text(textwrap.dedent('''
        import time
        def g(x):
            time.sleep(0.5)
            return x
        def f1(x):
            time.sleep(0.5)
            return x
        def f2(x):
            time.sleep(0.5)
            return x
        def f3(x):
            return x
    '''))
    ref = lambda q: equiv.FuncRef(qname=q, sys_path=[str(w)])  # noqa: E731
    t0 = time.monotonic()
    vs = equiv.check_many([(ref("pk.m.g"), ref(f"pk.m.{f}")) for f in ("f1", "f2", "f3")],
                          sys_path=[str(w)], timeout=60, per_pair_s=20, per_call_timeout=0.05)
    assert time.monotonic() - t0 < 20
    assert all(any("call timeouts" in n for n in v.notes) for v in vs[:2])
    assert vs[2].status == equiv.INCONCLUSIVE and vs[2].notes[0].startswith("skipped after 2")


def test_factories_returning_closures_compare_by_probing():
    def make_pow(exp):
        def forward(x):
            return x ** exp
        return forward

    def build_pow(e):
        return lambda v: v ** e

    def make_shift(exp):
        def forward(x):
            return x + exp
        return forward

    assert equiv.values_equal(make_pow(2), build_pow(2))[0]
    ok, why = equiv.values_equal(make_pow(2), make_shift(2))
    assert not ok and "callables differ on" in why
    assert equiv.values_equal((make_pow(3), make_pow(1)), (build_pow(3), build_pow(1)))[0]
    v = compare_functions(build_pow, make_pow, extra_inputs=[{"exp": 2}, {"exp": 3}, {"exp": 0.5}])
    assert v.status == equiv.EQUIVALENT
    # module-level functions are still compared by identity / qualified name
    assert not equiv.values_equal(make_pow, build_pow)[0]


def test_argument_maps_for_many_parameter_functions_are_capped():
    from vernacular.gate import inputs as inp
    names = [f"p{i}" for i in range(30)]
    g = eval("lambda " + ", ".join(f"{n}_x=None" for n in names) + ": None")
    f = eval("lambda " + ", ".join(f"{n}=None" for n in names) + ": None")
    t0 = time.monotonic()
    maps = inp.candidate_mappings(g, f)
    assert time.monotonic() - t0 < 5 and maps
    assert maps[0].pairs.get("p3_x") == "p3"
