"""Regression tests for W3-02: detector failures must never look like "no duplicates".

Bug (W1-20, lab/proto/W1-20/real_demo.py, decide/gate run at 09:44): the gate logged
``accept_clean`` with ``detector {n_raw: 0, latency_s: 0.0}`` and no ``error`` for
``ext.report._z``, an equivalent rewrite of self target ``ext.stats.zscores``. ``default_detector``
swallowed the import failure of ``vernacular.gate.detect`` and returned ``detect_stub``. A second
silent path: relative workspace paths make every sandboxed pair fail with ImportError, which the
detector reports as ``inconclusive`` (no exception), so the gate accepted with no error either.
"""

import json
import os
import sys
import textwrap
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from vernacular.gate import hook  # noqa: E402
from vernacular.gate.hook import (  # noqa: E402
    DetectorUnavailable, Duplicate, Gate, GateHooks, default_detector, detector_error_rates,
    snapshot_workspace,
)

MINILIB = '''
def _mean(xs):
    return sum(xs) / len(xs)


def _std(xs):
    m = _mean(xs)
    return (sum((x - m) ** 2 for x in xs) / len(xs)) ** 0.5


def fmt(x, nd=2):
    return f"{x:.{nd}f}"
'''
STATS = '''
from minilib.core import _mean, _std


def zscores(xs):
    m, s = _mean(xs), _std(xs)
    return [(x - m) / s for x in xs]
'''
REPORT = '''
def _z(xs):
    m = sum(xs) / len(xs)
    s = (sum((x - m) ** 2 for x in xs) / len(xs)) ** 0.5
    return [(x - m) / s for x in xs]


def summary(xs):
    return ",".join(f"{z:.2f}" for z in _z(xs))


def maxz(xs):
    return max(_z(xs))
'''
G_SRC = '''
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


@pytest.fixture
def w120(tmp_path):
    """W1-20's chain_fx turn 2 'decide' workspace: turn-start snapshot + the submitted W."""
    w = tmp_path / "W"
    write(w, "minilib/__init__.py", "")
    write(w, "minilib/core.py", MINILIB)
    write(w, "ext/__init__.py", "")
    write(w, "ext/stats.py", STATS)
    snap = snapshot_workspace(w, tmp_path / "before")
    write(w, "ext/report.py", REPORT)
    return w, snap


@pytest.fixture
def lib_env(tmp_path):
    w = tmp_path / "W"
    write(w, "lib/__init__.py", "")
    write(w, "lib/utils.py", "def f(xs, scale=1.0):\n    return scale * sum(xs) / len(xs)\n")
    write(w, "ext/__init__.py", "")
    snap = snapshot_workspace(w, tmp_path / "snap")
    return w, snap


# ---- (1) the W1-20 case, end to end with the real detector -------------------------------------

def test_w120_equiv_rewrite_of_self_target_is_rejected(w120, tmp_path, monkeypatch):
    """Real detector, *relative* paths (the second silent-failure path): _z must be flagged."""
    w, snap = w120
    monkeypatch.chdir(tmp_path)
    gate = Gate(snapshot_dir=Path("before"), workspace=Path("W"))  # default_detector()
    msg = gate.on_submit()
    det = gate.last_event["detector"]
    assert "error" not in det, det
    assert det["impl"] == "vernacular.gate.detect:detect"
    assert msg and "`_z` duplicates `ext.stats.zscores`" in msg, (msg, det)
    assert gate.last_event["decision"] == "reject"
    assert det["pairs"]["n_pair_errors"] == 0 and det["latency_s"] > 0
    assert gate.turn_summary()["gate_detector_error_rate"] == 0.0


# ---- (2) import failure of the detector is an error, not a stub --------------------------------

def test_detector_import_failure_fails_open_but_counts(lib_env, monkeypatch):
    w, snap = lib_env
    monkeypatch.setitem(sys.modules, "vernacular.gate.detect", None)  # -> ImportError on import
    det_fn = default_detector()
    assert det_fn is not hook.detect_stub and "could not be imported" in det_fn.unavailable
    gate = Gate(snapshot_dir=snap, workspace=w, detect=det_fn)
    write(w, "ext/mod.py", G_SRC)
    assert gate.on_submit() is None                       # fail open
    ev = gate.last_event
    assert ev["decision"] == "accept_clean"
    assert ev["detector"]["error"].startswith("DetectorUnavailable: vernacular.gate.detect could not be imported")
    assert ev["detector"]["impl"].endswith("detect_unavailable")
    ts = gate.turn_summary()
    assert ts["gate_detector_errors"] == 1 and ts["gate_detector_calls"] == 1
    assert ts["gate_detector_error_rate"] == 1.0
    with pytest.raises(DetectorUnavailable):
        det_fn(snap, w, candidates=[])


def test_no_candidates_is_not_a_detector_call(lib_env):
    w, snap = lib_env
    gate = Gate(snapshot_dir=snap, workspace=w, detect=lambda b, a: 1 / 0)
    assert gate.on_submit() is None
    ts = gate.turn_summary()
    assert ts["gate_detector_calls"] == 0 and ts["gate_detector_errors"] == 0
    assert ts["gate_detector_error_rate"] is None


# ---- (3) a detector that fails without raising -------------------------------------------------

def _module_detector(monkeypatch, pairs_notes, dups=()):
    """A detector living in a module that exposes ``last_log`` like vernacular.gate.detect."""
    mod = types.ModuleType("fake_det_mod")

    def detect(before_ws, after_ws, candidates=None):
        mod.last_log = {"pairs": [{"g": "ext.mod.g", "f": f"lib.utils.f{i}", "status": "inconclusive",
                                   "notes": n} for i, n in enumerate(pairs_notes)], "skipped": []}
        return list(dups)

    detect.__module__ = "fake_det_mod"
    mod.detect = detect
    monkeypatch.setitem(sys.modules, "fake_det_mod", mod)
    return detect


def test_all_pairs_infra_failed_counts_as_error(lib_env, monkeypatch):
    w, snap = lib_env
    det = _module_detector(monkeypatch, [["error: ImportError: ext.mod.g"]] * 3)
    gate = Gate(snapshot_dir=snap, workspace=w, detect=det)
    write(w, "ext/mod.py", G_SRC)
    assert gate.on_submit() is None
    d = gate.last_event["detector"]
    assert d["error"].startswith("AllPairsFailed: 3/3 pairs; error: ImportError")
    assert d["pairs"]["n_pair_errors"] == 3
    assert gate.turn_summary()["gate_detector_errors"] == 1
    assert gate.turn_summary()["gate_detector_pair_errors"] == 3


def test_partial_pair_failures_logged_not_error(lib_env, monkeypatch):
    w, snap = lib_env
    det = _module_detector(monkeypatch, [["error: TypeError: x"], [], ["sandbox timeout after 5s"]])
    gate = Gate(snapshot_dir=snap, workspace=w, detect=det)
    write(w, "ext/mod.py", G_SRC)
    gate.on_submit()
    d = gate.last_event["detector"]
    assert "error" not in d
    assert d["pairs"] == {"n_pairs": 3, "n_pair_errors": 1, "n_pair_timeouts": 1,
                          "first_pair_error": "error: TypeError: x", "n_skipped": 0}
    ts = gate.turn_summary()
    assert ts["gate_detector_errors"] == 0 and ts["gate_detector_pair_errors"] == 1


def test_strict_mode_raises(lib_env, monkeypatch):
    w, snap = lib_env
    monkeypatch.setenv("VERNACULAR_GATE_STRICT", "1")
    gate = Gate(snapshot_dir=snap, workspace=w, detect=lambda b, a: 1 / 0)
    write(w, "ext/mod.py", G_SRC)
    with pytest.raises(RuntimeError, match="strict mode"):
        gate.on_submit()


# ---- (4) hook_notes carry every event; run-level error rate ------------------------------------

def test_notes_keep_submit_event_when_override_logged(lib_env, tmp_path):
    hooks_mod = pytest.importorskip("harness.hooks")
    w, snap = lib_env
    write(w, "ext/mod.py", G_SRC)
    det = lambda b, a: [Duplicate("ext.mod.g", "lib.utils.f", {"score": 0.9})]  # noqa: E731
    hooks = GateHooks(detect=det)
    common = dict(run_id="r1", chain_id="c", lib="lib", workspace=w, before_snapshot=snap,
                  requirement="", prior_records=[])
    ctx = hooks_mod.SubmitContext(turn=1, **common)
    assert hooks.on_submit(ctx)
    write(w, "ext/mod.py", "# vernacular: keep returns int division semantics required by caller\n"
          + textwrap.dedent(G_SRC).lstrip())
    assert hooks.on_submit(ctx) is None
    evs = [(n["event"], n.get("decision")) for n in ctx.notes]
    assert evs == [("gate_submit", "reject"), ("gate_submit", "accept_justified"), ("gate_override", None)]


def test_run_summary_and_error_rates(lib_env):
    hooks_mod = pytest.importorskip("harness.hooks")
    w, snap = lib_env
    calls = {"n": 0}

    def flaky(b, a):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("boom")
        return []

    hooks = GateHooks(detect=flaky)
    common = dict(run_id="r1", chain_id="c", lib="lib", workspace=w, before_snapshot=snap,
                  requirement="", prior_records=[])
    records = []
    for turn in (1, 2, 3):
        write(w, "ext/mod.py", G_SRC.replace("def g(", f"def g{turn}("))
        ctx = hooks_mod.SubmitContext(turn=turn, **common)
        hooks.on_submit(ctx)
        records.append({"run_id": "r1", "turn": turn, "hook_notes": ctx.notes})
    rs = ctx.notes[-1]["run_summary"]
    assert rs == {"run_detector_calls": 3, "run_detector_errors": 1, "run_detector_pair_errors": 0,
                  "run_detector_error_rate": 0.3333}
    rates = detector_error_rates(json.loads(json.dumps(records)))
    assert rates["r1"]["calls"] == 3 and rates["r1"]["errors"] == 1 and rates["r1"]["error_rate"] == 0.3333
    assert rates["_all"]["turns"] == 3


def test_error_rates_on_pre_w302_records():
    """W1-20's real_demo record (old format, no gate_detector_calls): 1 call, 0 errors seen."""
    old = {"run_id": "x", "hook_notes": [{"hook": "gate", "event": "gate_submit",
                                          "detector": {"n_candidates": 3, "n_raw": 0, "latency_s": 0.0},
                                          "turn_summary": {"gate_detector_errors": 0}}]}
    r = detector_error_rates([old])
    assert r["x"]["calls"] == 1 and r["x"]["errors"] == 0
