import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from vernacular.map import build_index, build_map, entry_line, pre_turn, rank, select
from vernacular.map.adapter import MapHooks, map_hooks
from vernacular.map.expand import LLMExpander, StaticExpander
from vernacular.map.retrieve import RankConfig, estimate_tokens, tokenize, used_by_self
from vernacular.map import eval_offline

ROOT = Path(__file__).resolve().parents[3]

LIB_UTILS = '''
"""Utilities."""
import colorsys

def desaturate(color, prop):
    """Decrease the saturation channel of a color by some percent.

    Longer description mentioning hls conversion.

    Parameters
    ----------
    color : str
    """
    h, l, s = colorsys.rgb_to_hls(*color)
    return colorsys.hls_to_rgb(h, l, s * prop)

def _normalize_kwargs(kws, artist=None):
    """Normalize keyword aliases."""
    out = {}
    for k in kws:
        out[k] = kws[k]
    return out

def outer(x):
    def inner(y):
        return y
    return inner(x)

class Palette:
    """A palette of colors."""
    def __init__(self, colors, n_colors=6):
        self.colors = colors
    def as_hex(self):
        """Return hex codes."""
        return [str(c) for c in self.colors]
    def __len__(self):
        return len(self.colors)
    @staticmethod
    def blend(a, b):
        """Blend two colors."""
        return a
'''

LIB_STATS = '''
def bootstrap(data, n_boot=1000, func="mean", seed=None) -> list:
    """Resample data with replacement and compute a statistic."""
    import random
    rng = random.Random(seed)
    return [data[rng.randrange(len(data))] for _ in range(n_boot)]

def ci(a, which=95):
    """Return a percentile range from an array of values."""
    return a
'''


def make_ws(tmp: Path, ext_code: str | None = None) -> Path:
    ws = tmp / "W"
    lib = ws / "toylib"
    (lib / "tests").mkdir(parents=True)
    (lib / "__init__.py").write_text("")
    (lib / "utils.py").write_text(LIB_UTILS)
    (lib / "stats.py").write_text(LIB_STATS)
    (lib / "tests" / "test_utils.py").write_text("def test_secret_helper():\n    pass\n")
    ext = ws / "ext"
    ext.mkdir()
    (ext / "__init__.py").write_text("")
    if ext_code is not None:
        (ext / "colors.py").write_text(ext_code)
    # leakage bait: must never be indexed
    (ws / "reference.py").write_text("def leaked_reference():\n    pass\n")
    (ext / "reference.py").write_text("def leaked_reference2():\n    pass\n")
    (ext / "targets.json").write_text("{}")
    return ws


EXT = '''
from toylib.utils import desaturate

def muted(colors, prop=0.5):
    """Desaturate every color in a list."""
    return [desaturate(c, prop) for c in colors]

def _private_helper(x):
    return x
'''


# ------------------------------------------------------------------ index

def test_index_entries(tmp_path):
    idx = build_index(make_ws(tmp_path, EXT))
    q = idx.by_qname()
    assert {"toylib.utils.desaturate", "toylib.utils._normalize_kwargs", "toylib.utils.outer",
            "toylib.utils.Palette", "toylib.utils.Palette.as_hex", "toylib.utils.Palette.blend",
            "toylib.stats.bootstrap", "toylib.stats.ci", "ext.colors.muted",
            "ext.colors._private_helper"} <= set(q)
    # nested functions, dunders, tests and leakage bait are not indexed
    assert not any("inner" in k or "__len__" in k or "leaked" in k or "secret" in k for k in q)
    d = q["toylib.utils.desaturate"]
    assert d.signature == "(color, prop)"
    assert d.doc == "Decrease the saturation channel of a color by some percent."
    assert "hls conversion" in d.doc_body and "Parameters" not in d.doc_body
    assert d.file == "toylib/utils.py" and d.line == 5 and d.loc == 11
    assert d.origin == "repo" and not d.is_private
    assert "rgb_to_hls" in d.body_names
    assert q["toylib.utils._normalize_kwargs"].is_private
    assert q["toylib.utils.Palette"].signature == "(colors, n_colors=6)"
    assert q["toylib.utils.Palette.as_hex"].signature == "()"
    assert q["toylib.utils.Palette.blend"].signature == "(a, b)"  # staticmethod keeps first arg
    assert q["toylib.stats.bootstrap"].signature == "(data, n_boot=1000, func='mean', seed=None) -> list"
    assert q["toylib.stats.bootstrap"].signature_bare == "(data, n_boot, func, seed)"
    assert q["ext.colors.muted"].origin == "self"


def test_index_survives_broken_ext(tmp_path):
    ws = make_ws(tmp_path, "def broken(:\n")
    idx = build_index(ws)
    assert any("ext/colors.py" in e for e in idx.errors)
    assert "toylib.utils.desaturate" in idx.by_qname()


def test_index_seaborn_fast():
    src = ROOT / "repos" / "seaborn" / "seaborn"
    if not src.exists():
        pytest.skip("repos/seaborn missing")
    from vernacular.map import index as index_mod
    index_mod._CACHE.clear()
    t = time.time()
    idx = build_index(src.parent)  # repos/seaborn: only the seaborn package qualifies
    assert time.time() - t < 2.0
    q = idx.by_qname()
    assert "seaborn.utils.desaturate" in q
    assert not any(".tests." in k or k.startswith("tests.") for k in q)


# ------------------------------------------------------------------ retrieve

def test_tokenize():
    assert tokenize("relative_luminance") == ["relative", "luminance"]
    assert tokenize("ClusterGrid.colorListToMatrix") == ["cluster", "grid", "color", "list", "matrix"]
    assert tokenize("palettes colors normalized") == ["palette", "color", "normaliz"]
    assert tokenize("the value of a function") == []


def test_rank_relevant_first(tmp_path):
    idx = build_index(make_ws(tmp_path))
    r = rank(idx.entries, "Reduce the saturation of each color by a proportion.")
    assert r[0][1].qname == "toylib.utils.desaturate"
    r = rank(idx.entries, "Resample the data with replacement many times (bootstrap).")
    assert r[0][1].qname == "toylib.stats.bootstrap"


def test_select_always_includes_self_and_respects_budget(tmp_path):
    idx = build_index(make_ws(tmp_path, EXT))
    sel = select(idx.entries, "bootstrap confidence interval percentile", budget_tokens=10)
    assert [e.qname for _, e in sel.self_entries] == ["ext.colors.muted"]  # public self only
    assert sel.repo_entries == []  # nothing else fits
    sel = select(idx.entries, "bootstrap confidence interval percentile", budget_tokens=10_000,
                 cfg=RankConfig(usage_boost=0, module_boost=0))
    names = sel.qnames
    assert "toylib.stats.bootstrap" in names and "ext.colors.muted" in names
    # zero-score entries are not padded in
    assert "toylib.utils.outer" not in names
    used = sum(estimate_tokens(entry_line(e)) + 1 for _, e in sel.self_entries + sel.repo_entries)
    assert used == sel.tokens


def test_usage_boost(tmp_path):
    idx = build_index(make_ws(tmp_path, EXT))
    assert used_by_self(idx.entries) == {"toylib.utils.desaturate"}
    req = "Return a percentile range."
    on = {e.qname: s for s, e in rank(idx.entries, req)}
    off = {e.qname: s for s, e in rank(idx.entries, req, RankConfig(usage_boost=0, module_boost=0))}
    assert on["toylib.utils.desaturate"] > off["toylib.utils.desaturate"] == 0
    assert on["toylib.utils.Palette"] > 0  # module sibling


def test_expansion_bridges_vocabulary(tmp_path):
    idx = build_index(make_ws(tmp_path))
    req = "Estimate how uncertain the average is by redrawing."
    base = {e.qname: s for s, e in rank(idx.entries, req)}
    exp = rank(idx.entries, req, expansion="bootstrap resample")
    assert base["toylib.stats.bootstrap"] == 0
    assert exp[0][1].qname == "toylib.stats.bootstrap" and exp[0][0] > exp[1][0]


def test_extra_scorer_hook(tmp_path):
    idx = build_index(make_ws(tmp_path))
    fake = lambda req, ents: [1.0 if e.qname == "toylib.stats.ci" else 0.0 for e in ents]
    r = rank(idx.entries, "saturation", RankConfig(extra_scorers=[(5.0, fake)]))
    assert r[0][1].qname == "toylib.stats.ci"


# ------------------------------------------------------------------ render / adapter

def test_render_and_build_map(tmp_path):
    res = build_map(make_ws(tmp_path, EXT), "desaturate colors", budget_tokens=1500)
    t = res.text
    assert t.startswith("## Map of existing code")
    assert "### Your earlier code (ext/)" in t and "### Library internals" in t
    assert "toylib.utils.desaturate(color, prop)  # Decrease the saturation channel" in t
    assert "[toylib/utils.py:5]" in t
    assert t.index("ext.colors.muted") < t.index("toylib.utils.desaturate")
    assert "leaked" not in t
    assert estimate_tokens(t) <= 1500


def test_long_signature_drops_defaults(tmp_path):
    ws = make_ws(tmp_path)
    (ws / "toylib" / "big.py").write_text(
        "def cubehelix(n_colors=6, start=0, rot=0.4, gamma=1.0, hue=0.8, light=0.85, dark=0.15):\n"
        "    '''Make a cubehelix palette.'''\n    return 1\n")
    e = build_index(ws).by_qname()["toylib.big.cubehelix"]
    assert "toylib.big.cubehelix(n_colors, start, rot, gamma, hue, light, dark)" in entry_line(e)


def test_pre_turn_dict_and_object(tmp_path):
    ws = make_ws(tmp_path, EXT)
    log = tmp_path / "log" / "map.json"
    txt = pre_turn({"workspace": str(ws), "requirement": "bootstrap", "map_log_path": str(log)})
    assert "toylib.stats.bootstrap" in txt
    assert json.loads(log.read_text())["shown"][0]["qname"]
    assert pre_turn({"workspace": str(ws), "requirement": "x", "map_enabled": False}) == ""
    ctx = SimpleNamespace(workspace=ws, requirement="bootstrap", lib="toylib", chain_id="c",
                          turn=2, notes=[])
    h = map_hooks()
    assert "toylib.stats.bootstrap" in h.pre_turn(ctx)
    assert h.on_submit(ctx) is None
    assert ctx.notes[0]["hook"] == "map" and ctx.notes[0]["turn"] == 2


def test_pre_turn_requirement_path_guard(tmp_path):
    ws = make_ws(tmp_path)
    (tmp_path / "requirement.md").write_text("bootstrap")
    assert "bootstrap" in pre_turn({"workspace": ws, "requirement_path": tmp_path / "requirement.md"})
    with pytest.raises(ValueError):
        pre_turn({"workspace": ws, "requirement_path": ws / "reference.py"})


def test_harness_hooks_compat(tmp_path):
    hooks = pytest.importorskip("harness.hooks")
    h = hooks.load_hooks(["vernacular.map.adapter:map_hooks"])
    ws = make_ws(tmp_path)
    ctx = hooks.TurnContext(run_id="r", chain_id="c", turn=1, lib="toylib", workspace=ws,
                            before_snapshot=ws, requirement="bootstrap", prior_records=[])
    assert "toylib.stats.bootstrap" in h.pre_turn(ctx)


# ------------------------------------------------------------------ expand

def test_llm_expander_with_fake_completion_and_cache(tmp_path):
    calls = []

    def fake(**kw):
        calls.append(kw)
        return {"choices": [{"message": {"content": "bootstrap, resample"}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 5}}

    ex = LLMExpander(model="fake/model", cache_path=tmp_path / "c.json", completion=fake)
    assert ex("estimate uncertainty", "toylib") == "bootstrap, resample"
    assert "toylib" in calls[0]["messages"][0]["content"]
    assert ex("estimate uncertainty", "toylib") == "bootstrap, resample"
    assert len(calls) == 1 and ex.last_usage == {"cached": True}
    h = MapHooks(expander=ex)
    ctx = SimpleNamespace(workspace=make_ws(tmp_path), requirement="estimate uncertainty",
                          lib="toylib", notes=[])
    assert "toylib.stats.bootstrap" in h.pre_turn(ctx)
    assert ctx.notes[0]["expansion"] == "bootstrap, resample"


def test_static_expander(tmp_path):
    p = tmp_path / "e.json"
    p.write_text(json.dumps({"_note": "x", "c1/turn_2": "bootstrap"}))
    ex = StaticExpander.from_file(p)
    assert ex.lookup("req", "lib", "c1/turn_2") == "bootstrap" and ex("req", "lib") == ""


# ------------------------------------------------------------------ offline eval

def make_tasks(tmp: Path) -> tuple[Path, Path]:
    repos = tmp / "repos"
    lib = repos / "toylib" / "toylib"
    lib.mkdir(parents=True)
    (lib / "__init__.py").write_text("")
    (lib / "utils.py").write_text(LIB_UTILS)
    (lib / "stats.py").write_text(LIB_STATS)
    tasks = tmp / "tasks"
    t1 = tasks / "toy_c01" / "turn_1"
    t2 = tasks / "toy_c01" / "turn_2"
    t1.mkdir(parents=True)
    t2.mkdir(parents=True)
    (t1 / "requirement.md").write_text("Write ext/colors.py with muted(colors): reduce saturation.")
    (t1 / "reference.py").write_text("# path: ext/colors.py\n" + EXT)
    (t1 / "intended_targets.json").write_text(json.dumps(
        {"repo": [{"qname": "toylib.utils.desaturate", "why": "x"}], "self": []}))
    (t2 / "requirement.md").write_text("Write ext/unc.py: resample data and report a percentile range.")
    (t2 / "reference.py").write_text("# path: ext/unc.py\nSECRET_TURN2 = 1\n")
    (t2 / "intended_targets.json").write_text(json.dumps(
        {"repo": ["toylib.stats.bootstrap", "toylib.stats.ci", "toylib.nope"],
         "self": [{"qname": "ext.colors.muted"}]}))
    (tasks / "toy_c01" / "turn_3").mkdir()           # half-written turn
    (tasks / "broken_c09").mkdir()                     # empty chain
    (tasks / "split.json").write_text("{}")             # stray file
    return tasks, repos


def test_eval_offline(tmp_path, capsys):
    tasks, repos = make_tasks(tmp_path)
    out = tmp_path / "r.json"
    assert eval_offline.main(["--tasks", str(tasks), "--repos", str(repos),
                              "--budgets", "200,1500", "--json", str(out)]) == 0
    text = capsys.readouterr().out
    assert "toy_c01/turn_3: SKIPPED" in text
    recs = {(r["chain"], r["turn"]): r for r in json.loads(out.read_text())}
    rows = {row["target"]: row for row in recs[("toy_c01", 2)]["rows"]}
    assert rows["toylib.stats.bootstrap"]["in@1500"]
    assert rows["ext.colors.muted"]["always_shown"] and rows["ext.colors.muted"]["in@200"]
    assert rows["toylib.nope"]["status"] == "not_indexed"
    assert recs[("toy_c01", 1)]["rows"][0]["in@1500"]


def test_eval_offline_no_tasks(tmp_path, capsys):
    assert eval_offline.main(["--tasks", str(tmp_path / "none")]) == 0
    assert "no evaluable turns" in capsys.readouterr().out


def test_eval_workspace_has_only_prior_references(tmp_path):
    tasks, repos = make_tasks(tmp_path)
    ws = tmp_path / "ws"
    ws.mkdir()
    eval_offline.build_workspace(ws, "toylib", repos, [tasks / "toy_c01" / "turn_1"])
    assert (ws / "ext" / "colors.py").exists() and not (ws / "ext" / "unc.py").exists()


# ================================================================== Map v2 (W2-05)

from vernacular.map.adapter import (MapHooks as _MH, map_hooks_full, map_hooks_random,
                                    parse_vmap, render_vmap, shown_qnames)
from vernacular.map.render import HEADER_V2, VMAP_HINT
from vernacular.map.retrieve import (call_graph, doc_text, full_pool, graph_neighbours,
                                     select_sections, strip_sections)

LIB_GRAPH = '''
def _walk(G, source):
    """Iterate over vertices reachable from a source vertex."""
    return [source]

def descendants(G, source):
    """All vertices reachable from source."""
    return set(_walk(G, source)) - {source}

def component_table(G):
    """Summarise every vertex.

    Parameters
    ----------
    G : graph
        A dependency structure of packages.

    Examples
    --------
    >>> component_table(manifest_example)
    """
    return {v: descendants(G, v) for v in G}

class Finder:
    """Searches things."""
    def __init__(self, G):
        self.G = G
    def __call__(self, x):
        """Run the search."""
        return descendants(self.G, x)
    def _cache(self):
        """Private cache of reachable vertices."""
        return {}
'''


def make_ws2(tmp: Path, ext_code: str | None = None) -> Path:
    ws = make_ws(tmp, ext_code)
    (ws / "toylib" / "graph.py").write_text(LIB_GRAPH)
    return ws


def test_full_docstring_fields(tmp_path):
    q = build_index(make_ws2(tmp_path)).by_qname()
    e = q["toylib.graph.component_table"]
    assert "dependency structure of packages" in e.doc_full and "Examples" in e.doc_full
    assert "dependency" not in e.doc_body                     # v1 summary stops at Parameters
    full = doc_text(e, "full")
    assert "dependency structure" in full and "manifest_example" not in full  # Examples dropped
    assert "manifest_example" in doc_text(e, "full_all")
    assert strip_sections("x\n\nNotes\n-----\nkeep\n\nReferences\n----------\ndrop") \
        .strip().endswith("keep")
    # param docs are searchable only with full docs
    ents = build_index(tmp_path / "W").entries
    v1 = {x.qname: s for s, x in rank(ents, "packages dependency", RankConfig.v1())}
    v2 = {x.qname: s for s, x in rank(ents, "packages dependency", RankConfig(prf_docs=0))}
    assert v1["toylib.graph.component_table"] == 0 < v2["toylib.graph.component_table"]


def test_no_underscore_penalty_for_module_level(tmp_path):
    idx = build_index(make_ws2(tmp_path))
    q = idx.by_qname()
    assert q["toylib.graph._walk"].owner_private and not q["toylib.graph.Finder.__call__"].owner_private
    assert q["toylib.graph.Finder._cache"].owner_private
    req = "iterate reachable vertices"
    old = {e.qname: s for s, e in rank(idx.entries, req, RankConfig.v1(prf_docs=0))}
    new = {e.qname: s for s, e in rank(idx.entries, req, RankConfig(prf_docs=0, graph_boost=0))}
    assert new["toylib.graph._walk"] > old["toylib.graph._walk"]           # module-level: no penalty
    ratio_old = old["toylib.graph.Finder._cache"] / max(1e-9, old["toylib.graph._walk"])
    ratio_new = new["toylib.graph.Finder._cache"] / max(1e-9, new["toylib.graph._walk"])
    assert ratio_new < ratio_old                                          # private method still is


def test_call_graph_and_neighbour_boost(tmp_path):
    ext = "from toylib.graph import component_table\n\ndef report(G):\n    return component_table(G)\n"
    idx = build_index(make_ws2(tmp_path, ext))
    g = call_graph(idx.entries)
    assert g["toylib.graph.component_table"] == {"toylib.graph.descendants"}
    assert "toylib.graph._walk" in g["toylib.graph.descendants"]
    assert "toylib.graph.descendants" in g["toylib.graph.Finder.__call__"]
    used = used_by_self(idx.entries)
    assert used == {"toylib.graph.component_table"}
    assert graph_neighbours(idx.entries, used) == {"toylib.graph.descendants"}
    assert "toylib.graph.Finder.__call__" in graph_neighbours(idx.entries, {"toylib.graph.Finder"})
    req = "colour things"
    off = {e.qname: s for s, e in rank(idx.entries, req, RankConfig(graph_boost=0, prf_docs=0))}
    on = {e.qname: s for s, e in rank(idx.entries, req, RankConfig(prf_docs=0, graph_boost=0.25))}
    assert on["toylib.graph.descendants"] > off["toylib.graph.descendants"]
    assert on["toylib.stats.ci"] == off["toylib.stats.ci"]


def test_prf_adds_terms_from_top_docs(tmp_path):
    idx = build_index(make_ws2(tmp_path))
    info: dict = {}
    r = rank(idx.entries, "saturation", RankConfig(), info=info)
    assert r[0][1].qname == "toylib.utils.desaturate"
    assert "saturation" not in info["prf_terms"] and "desaturate" in info["prf_terms"]
    info0: dict = {}
    rank(idx.entries, "nothing matches zzz", RankConfig(), info=info0)
    assert info0["prf_terms"] == []


def test_prf_on_larger_corpus(tmp_path):
    ws = make_ws(tmp_path)
    filler = "\n".join(f"def f{i}(x):\n    '''Unrelated helper number {i} about topic{i}.'''\n    return x\n"
                       for i in range(40))
    (ws / "toylib" / "filler.py").write_text(filler)
    idx = build_index(ws)
    info: dict = {}
    r = rank(idx.entries, "resample with replacement", RankConfig(prf_docs=3, prf_terms=3), info=info)
    assert r[0][1].qname == "toylib.stats.bootstrap"
    assert info["prf_terms"] and all(t not in ("resample", "replacement") for t in info["prf_terms"])
    # PRF terms raise entries sharing vocabulary with the top doc (statistic/compute) above zero
    base = {e.qname: s for s, e in rank(idx.entries, "resample with replacement", RankConfig(prf_docs=0))}
    prf = {e.qname: s for s, e in r}
    assert sum(1 for q in prf if prf[q] > 0) >= sum(1 for q in base if base[q] > 0)


def test_sections_separate_budgets(tmp_path):
    ext = "\n".join(f"def helper_{i}(a, b):\n    '''Helper {i} doc that is fairly long text.'''\n    return a\n"
                    for i in range(30)) + "\ndef _hidden():\n    pass\n"
    idx = build_index(make_ws(tmp_path, ext))
    sel = select_sections(idx.entries, "bootstrap percentile", self_budget=600, repo_budget=50)
    assert sel.mode == "ranked" and sel.self_tokens <= 600 and sel.repo_tokens <= 50
    shown_self = [e.qname for _, e in sel.self_entries]
    assert len(shown_self) == 30 and "ext.colors._hidden" not in shown_self
    assert shown_self == sorted(shown_self, key=lambda q: int(q.rsplit("_", 1)[1]))  # file order
    assert all(e.origin == "repo" for _, e in sel.repo_entries)
    assert sel.self_style in ("full", "compact")
    # starving the self budget degrades the rendering, never ranks ext/ out silently
    tight = select_sections(idx.entries, "x", self_budget=60, repo_budget=0)
    assert tight.self_style in ("names", "truncated") and tight.self_tokens <= 60
    if tight.self_style == "truncated":
        assert tight.self_omitted + len(tight.self_entries) == 30
    from vernacular.map.render import render_sections
    txt = render_sections(tight)
    assert "ext.colors: helper_0, helper_1" in txt
    # the repo budget is independent of how much ext/ code exists
    a = select_sections(idx.entries, "bootstrap percentile", repo_budget=1200)
    b = select_sections(build_index(make_ws(tmp_path / "other")).entries, "bootstrap percentile",
                        repo_budget=1200)
    assert {e.qname for _, e in a.repo_entries} == {e.qname for _, e in b.repo_entries}  # (idf shifts order)


def test_build_map_v2_text_and_record(tmp_path):
    ws = make_ws(tmp_path, EXT)
    res = build_map(ws, "bootstrap a percentile interval", vmap_hint=True)
    t = res.text
    assert t.startswith(HEADER_V2) and VMAP_HINT in t
    assert t.index("### Your earlier code (ext/)") < t.index("### Library internals")
    rec = res.record()
    assert rec["map_version"] == 2 and rec["mode"] == "ranked"
    assert rec["shown_qnames"][0] == "ext.colors.muted"
    assert {r["section"] for r in rec["shown"]} == {"self", "repo"}
    assert all(q in t for q in rec["shown_qnames"])            # logged == rendered
    assert "toylib.stats.bootstrap" in rec["shown_qnames"]
    capped = build_map(ws, "bootstrap a percentile interval", budget_tokens=120)
    assert estimate_tokens(capped.text) <= 140 and capped.record()["repo_budget"] < 1200
    v1 = build_map(ws, "bootstrap", mode="v1")
    assert v1.record()["map_version"] == 1 and v1.text.startswith("## Map of existing code")


def test_control_modes(tmp_path):
    ws = make_ws2(tmp_path, EXT)
    idx = build_index(ws)
    full = build_map(ws, "", mode="full", index=idx)
    names = set(full.selection.qnames)
    assert "toylib.graph._walk" in names and "toylib.utils._normalize_kwargs" in names  # module-level
    assert "toylib.graph.Finder.__call__" in names            # public class in a public module
    assert "toylib.graph.Finder._cache" not in names          # private method: only in full_all
    assert "toylib.graph.Finder._cache" in {e.qname for e in full_pool(idx.entries, everything=True)}
    assert "ext.colors.muted" in names
    r1 = build_map(ws, "", mode="random", repo_budget=200, seed=1, index=idx)
    r1b = build_map(ws, "", mode="random", repo_budget=200, seed=1, index=idx)
    r2 = build_map(ws, "", mode="random", repo_budget=200, seed=2, index=idx)
    assert r1.selection.qnames == r1b.selection.qnames
    assert r1.selection.repo_tokens <= 200 and r1.selection.repo_entries
    assert r1.selection.qnames != r2.selection.qnames or len(idx.entries) < 3
    so = build_map(ws, "bootstrap", mode="self_only", index=idx)
    assert so.selection.repo_entries == [] and "ext.colors.muted" in so.text
    with pytest.raises(ValueError):
        build_map(ws, "", mode="bogus", index=idx)
    assert map_hooks_full().pre_turn({"workspace": ws, "requirement": "x"}).count("toylib.") > 5
    ctx = {"workspace": ws, "requirement": "x", "chain_id": "c", "turn": 1, "notes": []}
    assert map_hooks_random().pre_turn(ctx) == map_hooks_random().pre_turn(dict(ctx, notes=[]))


def test_parse_vmap():
    assert parse_vmap("vmap shortest path") == "shortest path"
    assert parse_vmap("  vmap 'kernel density'  ") == "kernel density"
    assert parse_vmap("echo vmap foo bar") == "foo bar"
    assert parse_vmap("vmap foo && cat x.py") == "foo"
    assert parse_vmap("vmap") == ""
    assert parse_vmap("vmapper x") is None
    assert parse_vmap("cat vmap.py") is None
    assert parse_vmap("ls\nvmap x") is None
    assert parse_vmap("") is None


def test_vmap_on_action_and_logging(tmp_path):
    ws = make_ws(tmp_path, EXT)
    h = map_hooks()
    ctx = SimpleNamespace(workspace=ws, requirement="r", lib="toylib", chain_id="c", turn=2,
                          notes=[], step=3)
    assert h.on_action(ctx, "ls ext", "colors.py") is None
    out = h.on_action(ctx, "vmap resample replacement", "bash: vmap: command not found")
    assert out.startswith("[vmap]") and "toylib.stats.bootstrap" in out and "leaked" not in out
    note = ctx.notes[-1]
    assert note["hook"] == "vmap" and note["step"] == 3 and note["terms"] == "resample replacement"
    assert note["shown_qnames"][0] == "toylib.stats.bootstrap"
    assert len(note["shown_qnames"]) <= 15
    assert all(q in out for q in note["shown_qnames"])
    assert "usage" in h.on_action(ctx, "vmap", "")
    assert "no functions match" in h.on_action(ctx, "vmap zzzqqq", "")
    # private and ext/ entries are searchable
    assert "ext.colors.muted" in h.on_action(ctx, "vmap desaturate list colors", "")
    assert "toylib.utils._normalize_kwargs" in h.on_action(ctx, "vmap normalize keyword aliases", "")
    # <= 15 entries on a big corpus
    (ws / "toylib" / "many.py").write_text("\n".join(
        f"def resample_{i}(x):\n    '''Resample variant {i}.'''\n    return x\n" for i in range(40)))
    out = h.on_action(ctx, "vmap resample", "")
    assert len(out.splitlines()) == 16
    assert render_vmap("x", []) .startswith("[vmap] no functions")
    assert _MH(vmap=False).on_action(ctx, "vmap x", "") is None


def test_shown_qnames_for_triage(tmp_path):
    ws = make_ws(tmp_path, EXT)
    h = map_hooks()
    ctx = SimpleNamespace(workspace=ws, requirement="bootstrap percentile", lib="toylib",
                          chain_id="c", turn=2, notes=[], step=1)
    h.pre_turn(ctx)
    h.on_action(ctx, "vmap saturation", "")
    s = shown_qnames(ctx.notes)
    assert s["ext.colors.muted"] == ["map:self"]
    assert "map:repo" in s["toylib.stats.bootstrap"]
    assert "vmap@1" in s["toylib.utils.desaturate"]


def test_harness_on_action_vmap_end_to_end(tmp_path):
    """Scripted mini session through harness.run_chain (local sandbox): `vmap` is answered."""
    pytest.importorskip("minisweagent")
    run_chain = pytest.importorskip("harness.run_chain").run_chain
    import yaml
    fx = ROOT / "harness" / "tests" / "fixtures"
    script = tmp_path / "s.yaml"
    script.write_text(yaml.safe_dump({"turns": [[
        "vmap mean of values", "cat minilib/core.py", "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"]]}))
    out = run_chain(fx / "chain_fx", lib_src=fx / "minilib_repo" / "minilib", results_dir=tmp_path / "res",
                    model=f"scripted:{script}", hooks_spec=["vernacular.map.adapter:map_hooks"],
                    sandbox="local", max_turns=1)
    rec = json.loads(Path(out["jsonl"]).read_text().splitlines()[0])
    assert rec["action_hook"]["n_interventions"] == 1
    ev = rec["action_hook"]["events"][0]
    assert ev["command"].startswith("vmap") and ev["text"].startswith("[vmap]")
    kinds = [n["hook"] for n in rec["hook_notes"]]
    assert kinds == ["map", "vmap"]
    assert "vmap <words>" in rec["pre_turn_text"]
    vm = rec["hook_notes"][1]
    assert vm["shown_qnames"] and all(q.startswith(("minilib.", "ext.")) for q in vm["shown_qnames"])


def test_self_section_follows_harness_self_listing(tmp_path):
    from vernacular.map.adapter import map_hooks_repoonly
    ws = make_ws(tmp_path, EXT)
    base = dict(workspace=ws, requirement="bootstrap percentile", lib="toylib", chain_id="c", turn=2)
    ctx = SimpleNamespace(**base, notes=[], self_listing="")
    assert "### Your earlier code (ext/)" in map_hooks().pre_turn(ctx)
    assert ctx.notes[-1]["self_section_shown"] is True
    ctx = SimpleNamespace(**base, notes=[], self_listing="Note: earlier you wrote ext.colors.muted(...)")
    txt = map_hooks().pre_turn(ctx)
    assert "### Your earlier code" not in txt and "toylib.stats.bootstrap" in txt
    rec = ctx.notes[-1]
    assert rec["harness_self_listing"] and not rec["self_section_shown"] and rec["self_style"] == "off"
    assert all(r["section"] == "repo" for r in rec["shown"])
    ctx = SimpleNamespace(**base, notes=[], self_listing="")
    assert "### Your earlier code" not in map_hooks_repoonly().pre_turn(ctx)
    ctx = SimpleNamespace(**base, notes=[], self_listing="x")
    assert "### Your earlier code" in MapHooks(self_section="on").pre_turn(ctx)
    hooks = pytest.importorskip("harness.hooks")
    if "self_listing" in hooks.TurnContext.__dataclass_fields__:
        tc = hooks.TurnContext(run_id="r", chain_id="c", turn=2, lib="toylib", workspace=ws,
                               before_snapshot=ws, requirement="bootstrap", prior_records=[],
                               self_listing="listing")
        assert "### Your earlier code" not in map_hooks().pre_turn(tc)


def test_whitespace_only_docstring_does_not_crash():
    """sympy has docstrings that are only spaces; indexing them crashed the Map (G1 full run, sympy chains)."""
    import ast
    from vernacular.map import index
    for src in ('def f():\n    """        """\n    return 1\n', 'class C:\n    """    """\n'):
        node = ast.parse(src).body[0]
        assert index._doc_parts(node) == ("", "")
