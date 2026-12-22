"""W3-02: star re-exports (W2-14 F4). networkx's __init__ re-exports everything with chained
`from ... import *`, so `nx.degree_histogram(G)` must canonicalize to
networkx.classes.function.degree_histogram. Before the fix the gate (a) did not drop a claim as
g_already_calls_f when g already called f, and (b) never marked a fix `resolved_call`: compliant
agents were rejected twice, then force-accepted."""
import pytest

pytest.importorskip("networkx")


import shutil
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from vernacular.gate.hook import (  # noqa: E402
    Duplicate, Gate, ModuleIndexer, WorkspaceIndex, diff_workspaces, index_workspace, snapshot_workspace,
)

NX_SRC = ROOT / "repos" / "networkx" / "networkx"
F = "networkx.classes.function.degree_histogram"

REIMPL = '''
def g(G):
    counts = {}
    for _, d in G.degree():
        counts[d] = counts.get(d, 0) + 1
    dmax = max(counts) if counts else -1
    return [counts.get(i, 0) for i in range(dmax + 1)]
'''
CALLS_NX = '''
import networkx as nx


def g(G):
    return nx.degree_histogram(G)
'''
CALLS_STAR = '''
from networkx import *


def g(G):
    return degree_histogram(G)
'''


def write(ws: Path, rel: str, src: str):
    p = ws / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(textwrap.dedent(src))


@pytest.fixture(scope="module")
def nx_snap(tmp_path_factory):
    """Turn-start snapshot of a real networkx workspace (tests/ and conftest removed, per CONTRACT)."""
    if not NX_SRC.is_dir():
        pytest.skip("repos/networkx not present")
    base = tmp_path_factory.mktemp("nx")
    w = base / "W"
    shutil.copytree(NX_SRC, w / "networkx",
                    ignore=shutil.ignore_patterns("tests", "conftest.py", "__pycache__", "*.pyc"))
    write(w, "ext/__init__.py", "")
    snap = snapshot_workspace(w, base / "snap")
    return w, snap, index_workspace(snap)


@pytest.fixture
def nx_ws(nx_snap, tmp_path):
    w0, snap, before = nx_snap
    w = tmp_path / "W"
    shutil.copytree(w0, w)
    return w, snap, before


def _det(evidence=None):
    def detect(before_ws, after_ws):  # claims (g, f) by name, whatever g's body is
        return [Duplicate("ext.m.g", F, evidence or {"score": 0.9})]
    return detect


def test_index_canonicalizes_nx_star_reexports(nx_snap):
    _, _, before = nx_snap
    assert before.canonical("networkx.degree_histogram") == F
    assert before.canonical("networkx.shortest_path") == \
        "networkx.algorithms.shortest_paths.generic.shortest_path"
    assert before.canonical("networkx.Graph.add_edge") == "networkx.classes.graph.Graph.add_edge"
    assert before.canonical("networkx.no_such_function") == "networkx.no_such_function"


def test_claim_dropped_when_g_already_calls_f_via_nx(nx_ws):
    w, snap, before = nx_ws
    write(w, "ext/m.py", CALLS_NX)
    gate = Gate(snapshot_dir=snap, workspace=w, detect=_det(), before_index=before)
    assert gate.on_submit() is None
    ev = gate.last_event
    assert ev["decision"] == "accept_clean"
    assert ev["detector"]["dropped"] == [{"g": "ext.m.g", "f": F, "why": "g_already_calls_f"}]


def test_claim_dropped_when_g_calls_f_via_star_import(nx_ws):
    w, snap, before = nx_ws
    write(w, "ext/m.py", CALLS_STAR)
    gate = Gate(snapshot_dir=snap, workspace=w, detect=_det(), before_index=before)
    assert gate.on_submit() is None
    assert gate.last_event["detector"]["dropped"][0]["why"] == "g_already_calls_f"


def test_reject_then_fix_with_nx_call_resolves(nx_ws):
    """The compliant-agent path: reimplementation rejected once, then `nx.degree_histogram` accepted."""
    w, snap, before = nx_ws
    write(w, "ext/m.py", REIMPL)

    def detect(before_ws, after_ws):  # behaves like the real detector: flags only the reimplementation
        src = (Path(after_ws) / "ext/m.py").read_text()
        return [Duplicate("ext.m.g", F, {"score": 0.9})] if "counts" in src else []

    gate = Gate(snapshot_dir=snap, workspace=w, detect=detect, before_index=before)
    msg = gate.on_submit()
    assert msg and f"`g` duplicates `{F}`" in msg
    write(w, "ext/m.py", CALLS_NX)
    assert gate.on_submit() is None
    assert gate.last_event["decision"] == "accept_resolved"
    assert gate.findings["ext.m.g"].status == "resolved_call"
    assert gate.n_rejections == 1 and not gate.closed


def test_w214_minimal_star_repro(tmp_path):
    """W2-14's 5-line reproduction: lib/__init__ star-imports lib.utils; g calls lib.f."""
    w = tmp_path / "W"
    write(w, "lib/__init__.py", "from lib.utils import *\n")
    write(w, "lib/utils.py", "__all__ = ['f']\n\ndef f(xs):\n    return sum(xs)\n\ndef _h():\n    return 1\n")
    write(w, "ext/__init__.py", "")
    snap = snapshot_workspace(w, tmp_path / "snap")
    write(w, "ext/m.py", "import lib\n\ndef g(xs):\n    return lib.f(xs)\n")
    gate = Gate(snapshot_dir=snap, workspace=w,
                detect=lambda b, a: [Duplicate("ext.m.g", "lib.utils.f", {"score": 0.9})])
    assert gate.on_submit() is None
    assert gate.last_event["detector"]["dropped"][0]["why"] == "g_already_calls_f"
    # names outside __all__ are not star-exported
    assert gate.before.canonical("lib._h") == "lib._h"


def test_public_api_and_prebuilt_index(tmp_path):
    """writetime.py's needs: ModuleIndexer alias maps keep resolving stars when an index is
    assembled from `files` by hand (as WriteTimeNudger._after_index does)."""
    w = tmp_path / "W"
    write(w, "lib/__init__.py", "from .utils import *\n")
    write(w, "lib/utils.py", "def f(xs):\n    return sum(xs)\n")
    snap = snapshot_workspace(w, tmp_path / "snap")
    before = index_workspace(snap)
    gate = Gate(snapshot_dir=snap, workspace=w, before_index=before, detect=lambda b, a: [])
    assert gate.before is before
    mi = ModuleIndexer("ext/m.py", "import lib\n\ndef g(xs):\n    return lib.f(xs)\n")
    files = dict(before.files)
    files["ext/m.py"] = ("h", mi.functions(), mi.aliases)
    funcs, aliases = {}, {}
    for rel, (_, fis, al) in files.items():
        aliases[rel[:-3].replace("/", ".").removesuffix(".__init__")] = al
        for fi in fis:
            funcs.setdefault(fi.qname, fi)
    after = WorkspaceIndex(funcs, aliases, [], files)
    assert gate.calls_f(after.funcs["ext.m.g"], "lib.utils.f", after)
    det = gate.run_detector(w, ["ext.m.g"], after, diff_workspaces(before, after))
    assert det["kept"] == [] and det["log"]["n_candidates"] == 1
