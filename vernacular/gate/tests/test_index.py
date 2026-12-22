"""Tests for vernacular/gate/index.py (candidate retrieval for the Gate)."""
from __future__ import annotations

import os
import textwrap
import time
from pathlib import Path

import pytest

from vernacular.gate import index as gi

ROOT = Path(__file__).resolve().parents[3]

LIB_UTILS = '''
import numpy as np


def moving_average(values, window=3):
    """Simple moving average of a 1-D sequence."""
    out = []
    total = 0.0
    for i, v in enumerate(values):
        total += v
        if i >= window:
            total -= values[i - window]
        if i >= window - 1:
            out.append(total / window)
    return out


def invert_dict(mapping):
    """Map each value to the set of keys that have it."""
    result = {}
    for key, value in mapping.items():
        result.setdefault(value, set()).add(key)
    return result


def clamp(x, lo, hi):
    return max(lo, min(x, hi))


def normalize_rows(matrix):
    m = np.asarray(matrix, dtype=float)
    sums = m.sum(axis=1, keepdims=True)
    return np.divide(m, sums, where=sums != 0)


def stub():
    """Not implemented here."""
    raise NotImplementedError


def outer():
    def inner(a):
        return a + 1
    return inner(1)


class Scaler:
    def __init__(self, k):
        self.k = k

    def scale(self, xs):
        return [x * self.k for x in xs]

    def abstract(self):
        pass
'''


def make_ws(tmp_path: Path, ext: dict[str, str] | None = None) -> Path:
    ws = tmp_path / "W"
    (ws / "lib").mkdir(parents=True)
    (ws / "lib" / "__init__.py").write_text("")
    (ws / "lib" / "utils.py").write_text(LIB_UTILS)
    (ws / "lib" / "tests").mkdir()
    (ws / "lib" / "tests" / "__init__.py").write_text("")
    (ws / "lib" / "tests" / "test_utils.py").write_text("def test_x():\n    assert 1\n")
    (ws / "lib" / "reference.py").write_text("def leaked():\n    return 1\n")
    (ws / "ext").mkdir()
    (ws / "ext" / "__init__.py").write_text("")
    for name, src in (ext or {}).items():
        (ws / "ext" / f"{name}.py").write_text(textwrap.dedent(src))
    return ws


# ----------------------------------------------------------------- extraction

def test_extraction_qnames_and_filters(tmp_path):
    ws = make_ws(tmp_path, {"prior": "def helper(a, b):\n    return a * b + 1\n"})
    recs = {r.qname: r for r in gi.records_from_workspace(ws)}
    assert {"lib.utils.moving_average", "lib.utils.invert_dict", "lib.utils.clamp",
            "lib.utils.normalize_rows", "lib.utils.outer", "lib.utils.Scaler.__init__",
            "lib.utils.Scaler.scale", "ext.prior.helper"} == set(recs)
    # stubs, nested functions, tests/ and leaked task files are not candidates
    assert recs["ext.prior.helper"].origin == "self"
    assert recs["lib.utils.clamp"].origin == "repo"
    assert recs["lib.utils.Scaler.scale"].is_method
    assert recs["lib.utils.Scaler.scale"].sig["n_params"] == 1   # self dropped


def test_syntax_error_file_is_reported_not_fatal(tmp_path):
    ws = make_ws(tmp_path, {"broken": "def f(:\n"})
    idx = gi.GateIndex.build(ws)
    assert any("broken.py" in e for e in idx.errors)
    assert "lib.utils.clamp" in idx.by_qname


# ----------------------------------------------------------------- rule 1

def test_no_callee_features_by_default():
    src = textwrap.dedent('''
    def f(data, n):
        arr = np.frobnicate(data)
        res = quuxify(arr, size=n)
        out = []
        out.append(len(res))
        return sorted(out)
    ''')
    rec = gi.records_from_source(src, "m")[0]
    toks = set(rec.lex)
    assert "frobnicate" not in toks and "quuxify" not in toks and "np" not in toks
    assert {"arr", "re", "size"} & toks          # locals / keywords still used
    assert {"len", "sorted", "append"} <= toks   # builtins are allowed
    assert not any("frobnicate" in k or "quuxify" in k for k in rec.astf)
    abl = gi.records_from_source(src, "m", include_callees=True)[0]
    assert {"frobnicate", "quuxify"} <= set(abl.lex)


# ----------------------------------------------------------------- retrieval

CLONE_INVERT = '''
def group_keys_by_value(d):
    out = {}
    for k, v in d.items():
        if v not in out:
            out[v] = set()
        out[v].add(k)
    return out
'''

CLONE_MAVG = '''
def rolling_mean(xs, w=3):
    """Rolling mean over a window."""
    res = []
    for j in range(w - 1, len(xs)):
        res.append(sum(xs[j - w + 1:j + 1]) / w)
    return res
'''


@pytest.mark.parametrize("src,target", [(CLONE_INVERT, "lib.utils.invert_dict"),
                                        (CLONE_MAVG, "lib.utils.moving_average")])
def test_clone_retrieves_original_first(tmp_path, src, target):
    ws = make_ws(tmp_path)
    assert gi.candidates(ws, src, k=3)[0] == target


def test_each_retriever_alone_and_fusions(tmp_path):
    idx = gi.GateIndex.build(make_ws(tmp_path))
    for methods in (["lex"], ["ast"], ["lex", "ast", "sig"]):
        for fusion in ("rrf", "z"):
            hits = idx.query(CLONE_INVERT, k=2, methods=methods, fusion=fusion)
            assert hits and hits[0].record.qname == "lib.utils.invert_dict"
            assert set(hits[0].parts) <= {"lex", "ast", "sig"}


def test_query_must_be_one_function(tmp_path):
    idx = gi.GateIndex.build(make_ws(tmp_path))
    with pytest.raises(ValueError):
        idx.query("def a():\n    return 1\ndef b():\n    return 2\n")


class FakeEmbedder:
    """Dense slot: bag-of-characters embedding, just to exercise the plumbing."""
    name = "fake"

    def embed(self, texts):
        return [[t.count(c) for c in "abcdefghijklmnopqrstuvwxyz_()[]{}:"] for t in texts]


def test_pluggable_embedder(tmp_path):
    ws = make_ws(tmp_path)
    idx = gi.GateIndex(gi.records_from_workspace(ws), embedder=FakeEmbedder())
    hits = idx.query(CLONE_INVERT, k=3)
    assert "dense" in hits[0].parts
    assert hits[0].record.qname == "lib.utils.invert_dict"


# ----------------------------------------------------------------- interface

def test_candidates_by_qname_and_self_exclusion(tmp_path):
    before = make_ws(tmp_path / "b", {"prior": CLONE_INVERT})
    after = make_ws(tmp_path / "a", {"prior": CLONE_INVERT, "new": CLONE_MAVG})
    # qname of a new function: resolved in after_ws, searched in before_ws
    assert gi.candidates(before, "ext.new.rolling_mean", k=1, after_ws=after) == \
        ["lib.utils.moving_average"]
    # an existing ext function never retrieves itself, but finds the repo original
    got = gi.candidates(before, "ext.prior.group_keys_by_value", k=3)
    assert "ext.prior.group_keys_by_value" not in got
    assert got[0] == "lib.utils.invert_dict"
    with pytest.raises(KeyError):
        gi.candidates(before, "ext.nope.f")


def test_self_duplicate_found_in_prior_ext(tmp_path):
    before = make_ws(tmp_path, {"prior": CLONE_MAVG})
    g = CLONE_MAVG.replace("rolling_mean", "window_avg").replace('"""Rolling mean over a window."""', "")
    got = gi.candidates(before, g, k=2)
    assert set(got) == {"ext.prior.rolling_mean", "lib.utils.moving_average"}


def test_changed_functions_and_submission(tmp_path):
    before = make_ws(tmp_path / "b", {"prior": CLONE_INVERT + "\n\ndef keep(x):\n    return x + 1\n"})
    after = make_ws(tmp_path / "a", {
        # keep unchanged (only a comment added), group_keys_by_value body changed, new file
        "prior": CLONE_INVERT.replace("out[v].add(k)", "out[v].add(k)\n    out.pop(None, None)")
                 + "\n\ndef keep(x):\n    # comment\n    return x + 1\n",
        "new": CLONE_MAVG})
    changed = {r.qname for r in gi.changed_functions(after, gi.get_index(before))}
    assert changed == {"ext.prior.group_keys_by_value", "ext.new.rolling_mean"}
    sub = gi.candidates_for_submission(before, after, k=2)
    assert set(sub) == changed
    assert sub["ext.new.rolling_mean"][0] == "lib.utils.moving_average"
    assert "ext.prior.group_keys_by_value" not in sub["ext.prior.group_keys_by_value"]


def test_index_cache_rebuilds_on_change(tmp_path):
    ws = make_ws(tmp_path)
    i1 = gi.get_index(ws)
    assert gi.get_index(ws) is i1
    p = ws / "ext" / "later.py"
    p.write_text("def fresh_thing(a):\n    return [a, a]\n")
    os.utime(p, ns=(time.time_ns() + 10**9, time.time_ns() + 10**9))
    i2 = gi.get_index(ws)
    assert i2 is not i1 and "ext.later.fresh_thing" in i2.by_qname


def test_subtokens():
    assert gi.subtokens("_plainBFS_v2") == ["plain", "bfs"]
    assert gi.subtokens("get_node_colors") == ["get", "node", "color"]


# ----------------------------------------------------------------- real repo smoke

@pytest.mark.skipif(not (ROOT / "repos" / "networkx" / "networkx").is_dir(),
                    reason="pinned networkx source not fetched")
def test_networkx_bfs_clone_smoke():
    src = '''
def reachable_set(G, n_total, start):
    visited = {start}
    queue = deque([start])
    while queue:
        cur = queue.popleft()
        for nb in G._adj[cur]:
            if nb not in visited:
                visited.add(nb)
                queue.append(nb)
        if len(visited) == n_total:
            break
    return visited
'''
    got = gi.candidates(ROOT / "repos" / "networkx", src, k=5)
    assert "networkx.algorithms.components.connected._plain_bfs" in got[:3]
