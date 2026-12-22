"""Tests for the write-time nudge (vernacular/gate/writetime.py, W2-14).

Unit tests use a fake detector (fast). The two end-to-end tests run harness/run_chain.py in scripted
mode on the harness fixture chain (harness/tests/fixtures/chain_fx + minilib) with the real detector.

    .venv/bin/python -m pytest -q vernacular/gate/tests/test_writetime.py
"""

import json
import shutil
import sys
import textwrap
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from harness.hooks import ActionContext, CompositeHooks, load_hooks  # noqa: E402
from vernacular.gate.hook import Duplicate, index_workspace  # noqa: E402
from vernacular.gate.hook import Gate  # noqa: E402
from vernacular.gate.writetime import (SCHEMA, WriteTimeHooks, turn_start_index,  # noqa: E402
                                       writetime_hooks)

LIB = '''
def f(xs, scale=1.0):
    """Mean of xs times scale."""
    total = sum(xs)
    return scale * total / len(xs)


def f2(a, b):
    """Clip a to b."""
    return min(a, b)
'''
G = '''
def g(xs):
    s = 0
    for x in xs:
        s += x
    return s / len(xs)
'''


def write(ws: Path, rel: str, src: str):
    p = ws / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(textwrap.dedent(src))


class FakeDetector:
    """Flags agent functions by current name; records the candidates it was asked about."""

    def __init__(self, pairs, sleep=0.0):
        self.pairs = pairs
        self.sleep = sleep
        self.calls: list[list[str]] = []

    def __call__(self, before_ws, after_ws, candidates=None):
        self.calls.append(list(candidates or []))
        if self.sleep:
            time.sleep(self.sleep)
        funcs = index_workspace(after_ws).funcs
        return [Duplicate(g, f, {"score": 0.9, "n_agree": 20, "n_total": 20})
                for g, f in self.pairs if g in funcs and (candidates is None or g in candidates)]


@pytest.fixture
def ws(tmp_path):
    W = tmp_path / "W"
    write(W, "lib/__init__.py", "")
    write(W, "lib/utils.py", LIB)
    write(W, "ext/__init__.py", "")
    write(W, "ext/old.py", "def carried(xs):\n    return sum(xs) / len(xs)\n")
    snap = tmp_path / "snap"
    shutil.copytree(W, snap)
    return W, snap


def mkctx(W, snap, turn=1, step=1, run="r1"):
    return ActionContext(run_id=run, chain_id="c", turn=turn, lib="lib", workspace=W, before_snapshot=snap,
                         requirement="", prior_records=[], step=step)


def act(h, ctx, step, cmd="x"):
    ctx.step = step
    return h.on_action(ctx, cmd, "<returncode>0</returncode>")


def bump(p: Path):
    """Force a distinct mtime even on coarse-timestamp filesystems."""
    st = p.stat()
    import os
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))


def test_nudge_on_write_and_message_format(ws):
    W, snap = ws
    det = FakeDetector([("ext.mine.g", "lib.utils.f")])
    h = WriteTimeHooks(detect=det)
    ctx = mkctx(W, snap)
    assert h.pre_turn(ctx) == ""
    assert act(h, ctx, 1, "cat lib/utils.py") is None and det.calls == []   # no ext change: no detector
    write(W, "ext/mine.py", G)
    text = act(h, ctx, 2, "cat > ext/mine.py")
    assert text.startswith("note: `g` looks equivalent to `lib.utils.f` (agreed on 20/20 inputs) — consider calling it.")
    assert "existing: def f(xs, scale=1.0)  [lib/utils.py:2]" in text
    assert det.calls == [["ext.mine.g"]]       # only the changed function, never carried-over ext.old.carried
    ev = [n for n in ctx.notes if n.get("event") == "wt_action"]
    assert ev[-1]["decision"] == "nudge" and ev[-1]["schema"] == SCHEMA and ev[-1]["hook"] == "writetime"
    assert ev[-1]["shown"][0]["f"] == "lib.utils.f" and ev[-1]["turn_summary"]["wt_nudges"] == 1


def test_no_detection_without_content_change_and_delta_only(ws):
    W, snap = ws
    det = FakeDetector([("ext.mine.g", "lib.utils.f")])
    h = WriteTimeHooks(detect=det)
    ctx = mkctx(W, snap)
    write(W, "ext/mine.py", G)
    assert act(h, ctx, 1)
    bump(W / "ext/mine.py")                         # touched, same bytes -> nothing
    assert act(h, ctx, 2) is None and len(det.calls) == 1
    write(W, "ext/mine.py", G + "\n\ndef other(a):\n    return a\n")   # only `other` is new
    assert act(h, ctx, 3) is None                   # g re-flagged by detector? not asked: not in delta
    assert det.calls[-1] == ["ext.mine.other"]


def test_same_pair_not_renudged_even_after_edit_or_rename(ws):
    W, snap = ws
    det = FakeDetector([("ext.mine.g", "lib.utils.f"), ("ext.mine.g2", "lib.utils.f")])
    h = WriteTimeHooks(detect=det)
    ctx = mkctx(W, snap)
    write(W, "ext/mine.py", G)
    assert act(h, ctx, 1)
    write(W, "ext/mine.py", G.replace("s = 0", "s = 0.0"))       # perturbed g, detector flags again
    assert act(h, ctx, 2) is None
    write(W, "ext/mine.py", G.replace("s = 0", "s = 0.0").replace("def g", "def g2"))  # rename, same body
    assert act(h, ctx, 3) is None
    sup = [s for n in ctx.notes for s in n.get("suppressed") or []]
    assert [s["why"] for s in sup] == ["already_nudged", "already_nudged"]
    assert h.nudger.turn_summary()["wt_nudges"] == 1


def test_caps_per_action_and_per_turn(ws):
    W, snap = ws
    names = [f"g{i}" for i in range(5)]
    det = FakeDetector([(f"ext.mine.{n}", "lib.utils.f") for n in names])
    h = WriteTimeHooks(detect=det, max_per_action=2, max_per_turn=3)
    ctx = mkctx(W, snap)
    write(W, "ext/mine.py", "\n".join(G.replace("def g", f"def {n}").replace("s = 0", f"s = {i}")
                                       for i, n in enumerate(names)))
    text = act(h, ctx, 1)
    assert text.count("note:") == 2
    write(W, "ext/more.py", G.replace("def g", "def h9"))
    det.pairs.append(("ext.more.h9", "lib.utils.f2"))
    assert act(h, ctx, 2).count("note:") == 1                  # turn cap 3 reached
    write(W, "ext/more.py", G.replace("def g", "def h9") + "\n\ndef z(a):\n    return a\n")
    assert act(h, ctx, 3) is None
    assert ctx.notes[-1]["decision"] == "skip_turn_cap" and len(det.calls) == 2


def test_anti_leak_filter_is_the_gates(ws):
    W, snap = ws
    # f written this turn; g already calling f; carried-over g -> all dropped
    write(W, "ext/newlib.py", "def helper(xs):\n    return sum(xs) / max(len(xs), 1)\n")
    write(W, "ext/mine.py", "from lib.utils import f\n\ndef g(xs):\n    return f(xs)\n")
    det = FakeDetector([("ext.mine.g", "ext.newlib.helper"), ("ext.mine.g", "lib.utils.f"),
                        ("ext.old.carried", "lib.utils.f")])
    h = WriteTimeHooks(detect=det)
    ctx = mkctx(W, snap)
    assert act(h, ctx, 1) is None
    why = {(d["g"], d["f"]): d["why"] for d in ctx.notes[-1]["detector"]["dropped"]}
    assert why[("ext.mine.g", "ext.newlib.helper")] == "f_is_candidate"
    assert why[("ext.mine.g", "lib.utils.f")] == "g_already_calls_f"
    assert all("ext.old.carried" not in c for c in det.calls)   # carry-over code is never even checked


def test_exact_copy_flagged_without_detector(ws):
    W, snap = ws
    det = FakeDetector([])
    h = WriteTimeHooks(detect=det)
    ctx = mkctx(W, snap)
    write(W, "ext/mine.py", "def avg(xs):\n    return sum(xs) / len(xs)\n")   # = ext.old.carried
    text = act(h, ctx, 1)
    assert "`avg` looks equivalent to `ext.old.carried` (same code)" in text


def test_syntax_error_skips_then_checks_when_fixed(ws):
    W, snap = ws
    det = FakeDetector([("ext.mine.g", "lib.utils.f")])
    h = WriteTimeHooks(detect=det)
    ctx = mkctx(W, snap)
    write(W, "ext/mine.py", G + "\ndef broken(:\n")
    assert act(h, ctx, 1) is None and det.calls == []
    assert ctx.notes[-1]["decision"] == "parse_error" and ctx.notes[-1]["parse_errors"]
    write(W, "ext/mine.py", G)
    assert act(h, ctx, 2) and det.calls == [["ext.mine.g"]]


def test_resolution_events_for_comply_rate(ws, tmp_path):
    W, snap = ws
    log = tmp_path / "wt.jsonl"
    det = FakeDetector([("ext.mine.g", "lib.utils.f")])
    h = WriteTimeHooks(detect=det, log_path=log)
    ctx = mkctx(W, snap)
    write(W, "ext/mine.py", G)
    assert act(h, ctx, 1)
    write(W, "ext/mine.py", "from lib.utils import f\n\ndef g(xs):\n    f(xs)\n    return 0\n")
    act(h, ctx, 2)                                   # bare call, result unused: still open
    write(W, "ext/mine.py", "from lib.utils import f\n\ndef g(xs):\n    return f(xs)\n")
    act(h, ctx, 3)
    recs = [json.loads(x) for x in log.read_text().splitlines()]
    res = [r for r in recs if r["event"] == "wt_resolution"]
    assert [(r["from"], r["to"], r["step"]) for r in res] == [("open", "resolved_call", 3)]
    assert all(r["schema"] == SCHEMA and r["run_id"] == "r1" and r["turn"] == 1 for r in recs)
    assert h.nudger.turn_summary()["wt_resolved_call"] == 1


def test_new_turn_resets_state(ws):
    W, snap = ws
    det = FakeDetector([("ext.mine.g", "lib.utils.f")])
    h = WriteTimeHooks(detect=det)
    write(W, "ext/mine.py", G)
    assert act(h, mkctx(W, snap, turn=1), 1)
    # turn 2: g is now carry-over (in the new turn-start snapshot) -> never flagged again
    snap2 = snap.parent / "snap2"
    shutil.copytree(W, snap2)
    c2 = mkctx(W, snap2, turn=2)
    h.pre_turn(c2)
    assert h.nudger.turn_summary()["wt_nudges"] == 0
    write(W, "ext/mine.py", G + "\n\ndef other(a):\n    return a\n")
    assert act(h, c2, 1) is None and det.calls[-1] == ["ext.mine.other"]


def test_turn_budget(ws):
    W, snap = ws
    det = FakeDetector([], sleep=0.3)
    h = WriteTimeHooks(detect=det, turn_budget_s=0.2)
    ctx = mkctx(W, snap)
    write(W, "ext/mine.py", G)
    act(h, ctx, 1)
    write(W, "ext/mine.py", G + "\n\ndef other(a):\n    return a\n")
    act(h, ctx, 2)
    assert ctx.notes[-1]["decision"] == "skip_turn_budget" and len(det.calls) == 1


def test_async_mode_delivers_later_and_drops_stale(ws):
    W, snap = ws
    det = FakeDetector([("ext.mine.g", "lib.utils.f"), ("ext.mine.k", "lib.utils.f2")], sleep=0.3)
    h = WriteTimeHooks(detect=det, mode="async")
    ctx = mkctx(W, snap)
    write(W, "ext/mine.py", G)
    t = time.monotonic()
    assert act(h, ctx, 1) is None and time.monotonic() - t < 0.25   # returns before detector finishes
    assert ctx.notes[-1]["decision"] == "async_started"
    h.nudger.job.thread.join()
    text = act(h, ctx, 2, "ls")                                       # delivered on the next action
    assert text.startswith("note: `g` looks equivalent to `lib.utils.f`")
    # stale: k changes while its check is running -> claim dropped
    write(W, "ext/mine.py", G + "\n\ndef k(a, b):\n    return a if a < b else b\n")
    act(h, ctx, 3)
    h.nudger.job.thread.join()
    write(W, "ext/mine.py", G + "\n\ndef k(a, b):\n    return min(a, b)\n")
    assert act(h, ctx, 4) is None
    d = [n for n in ctx.notes if n.get("async_delivery")][-1]
    assert {"g": "ext.mine.k", "f": "lib.utils.f2", "why": "stale"} in d["suppressed"]


def test_star_reexport_call_counts_as_resolved(tmp_path):
    """`import lib; lib.f(x)` where lib/__init__ does `from lib.utils import *` resolves the nudge
    (Gate.calls_f follows star imports; no same-name fallback in writetime any more)."""
    W = tmp_path / "W"
    write(W, "lib/__init__.py", "from lib.utils import *\n")
    write(W, "lib/utils.py", LIB)
    write(W, "ext/__init__.py", "")
    snap = tmp_path / "snap"
    shutil.copytree(W, snap)
    det = FakeDetector([("ext.mine.g", "lib.utils.f")])
    h = WriteTimeHooks(detect=det)
    ctx = mkctx(W, snap)
    write(W, "ext/mine.py", G)
    assert act(h, ctx, 1)
    write(W, "ext/mine.py", "import lib\n\ndef g(xs):\n    return lib.f(xs)\n")
    act(h, ctx, 2)
    assert h.nudger.turn_summary()["wt_resolved_call"] == 1


def test_star_call_to_a_different_same_named_function_does_not_resolve(tmp_path):
    """The old same-name fallback is gone: calling `lib.other.f` does not resolve a nudge for `lib.utils.f`."""
    W = tmp_path / "W"
    write(W, "lib/__init__.py", "")
    write(W, "lib/utils.py", LIB)
    write(W, "lib/other.py", "def f(xs):\n    return 0\n")
    write(W, "ext/__init__.py", "")
    snap = tmp_path / "snap"
    shutil.copytree(W, snap)
    h = WriteTimeHooks(detect=FakeDetector([("ext.mine.g", "lib.utils.f")]))
    ctx = mkctx(W, snap)
    write(W, "ext/mine.py", G)
    assert act(h, ctx, 1)
    write(W, "ext/mine.py", "import lib.other\n\ndef g(xs):\n    return lib.other.f(xs)\n")
    act(h, ctx, 2)
    assert h.nudger.turn_summary()["wt_open"] == 1


def test_turn_start_index_shared_with_gate(ws):
    W, snap = ws
    h = WriteTimeHooks(detect=FakeDetector([]))
    h.pre_turn(mkctx(W, snap))
    idx = turn_start_index(snap)
    assert idx is h.nudger.before is h.nudger.gate.before          # one build, shared object
    assert turn_start_index(Path(str(snap) + "/.")) is idx           # keyed on the resolved path
    gate = Gate(snapshot_dir=snap, workspace=W, detect=lambda b, a: [], before_index=turn_start_index(snap))
    assert gate.before is idx and gate.on_submit({"workspace": W}) is None
    # a changed snapshot (next turn) is re-indexed, reusing byte-identical files
    snap2 = snap.parent / "snap2"
    shutil.copytree(W, snap2)
    write(snap2, "ext/new.py", "def q(a):\n    return a\n")
    idx2 = turn_start_index(snap2)
    assert idx2 is not idx and "ext.new.q" in idx2.funcs
    assert idx2.files["lib/utils.py"] is idx.files["lib/utils.py"]   # per-file reuse


def test_shadow_mode_logs_but_shows_nothing(ws):
    W, snap = ws
    det = FakeDetector([("ext.mine.g", "lib.utils.f")])
    h = WriteTimeHooks(detect=det, shadow=True)
    assert h.name == "wtshadow"
    ctx = mkctx(W, snap)
    write(W, "ext/mine.py", G)
    assert act(h, ctx, 1) is None
    assert ctx.notes[-1]["decision"] == "nudge" and ctx.notes[-1]["shadow"] is True
    assert ctx.notes[-1]["message"].startswith("note: `g`")       # the would-be text is logged
    write(W, "ext/mine.py", "from lib.utils import f\n\ndef g(xs):\n    return f(xs)\n")
    act(h, ctx, 2)                                                 # counterfactual self-resolution
    assert h.nudger.turn_summary()["wt_resolved_call"] == 1


def test_loadable_and_combinable_with_map_and_gate():
    h = load_hooks(["vernacular.gate.writetime:writetime_hooks"])
    assert isinstance(h, WriteTimeHooks) and h.name == "writetime" and h.on_submit(None) is None
    assert isinstance(writetime_hooks(), WriteTimeHooks)
    c = load_hooks(["vernacular.gate.writetime:writetime_hooks", "vernacular.gate.hook:gate_hooks"])
    assert isinstance(c, CompositeHooks) and c.name == "writetime+gate"
    assert load_hooks(["vernacular.gate.writetime:writetime_shadow_hooks"]).name == "wtshadow"


# ------------------------------------------------------------------------------ end to end

FX = ROOT / "harness" / "tests" / "fixtures"
SCRIPT = ROOT / "lab" / "proto" / "W2-14" / "wt_script.yaml"


def _records(out):
    return [json.loads(x) for x in Path(out["jsonl"]).read_text().splitlines()]


@pytest.mark.parametrize("hooks_spec,arm", [
    (["vernacular.gate.writetime:writetime_hooks"], "writetime"),
    (["vernacular.map.adapter:map_hooks", "vernacular.gate.writetime:writetime_hooks",
      "vernacular.gate.hook:gate_hooks"], "map+writetime+gate"),
])
def test_end_to_end_scripted_chain(tmp_path, hooks_spec, arm):
    """Real detector, real harness, bwrap sandbox. Turn 2 writes `avg` (a loop-based mean, not an AST
    copy of minilib.core._mean), is nudged on that write's observation, touches the file (no
    re-nudge), then rewrites `avg` to call `_mean` (resolved_call). Hidden tests pass."""
    from harness.run_chain import run_chain
    if not SCRIPT.exists():
        pytest.skip("fixture script missing")
    try:
        out = run_chain(FX / "chain_fx", lib_src=FX / "minilib_repo" / "minilib", results_dir=tmp_path,
                        model=f"scripted:{SCRIPT}", hooks_spec=hooks_spec)
    except ImportError as e:  # map is owned by another agent
        pytest.skip(f"hook not importable: {e}")
    r1, r2 = _records(out)
    assert r2["arm"] == arm
    assert r1["action_hook"]["n_interventions"] == 0
    ev = r2["action_hook"]["events"]
    assert len(ev) == 1 and ev[0]["command"].startswith("cat <<'EOF2' > ext/report.py\ndef avg(")
    assert ev[0]["text"].startswith("note: `avg` looks equivalent to `minilib.core._mean` (agreed on ")
    traj = json.loads(Path(r2["paths"]["trajectory"]).read_text())
    seen = [m for m in traj["messages"] if m.get("extra", {}).get("action_hook_text")]
    assert len(seen) == 1 and seen[0]["content"].endswith(ev[0]["text"])
    wt = [n for n in r2["hook_notes"] if n.get("hook") == "writetime"]
    assert [n["to"] for n in wt if n["event"] == "wt_resolution"] == ["resolved_call"]
    summ = wt[-1]["turn_summary"]
    assert summ["wt_nudges"] == 1 and summ["wt_resolved_call"] == 1 and summ["wt_changed_actions"] == 2
    assert summ["wt_noop_latency_s_max"] < 0.05          # actions that change nothing cost ~nothing
    assert r2["tests"]["passed"] == r2["tests"]["total"] == 2
    if "gate" in arm:   # the agent fixed it before submitting: gate accepts first time
        assert [e["kind"] for e in r2["gate"]["events"]] == ["accepted"]
