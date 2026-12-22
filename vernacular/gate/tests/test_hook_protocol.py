"""Submit-protocol tests for vernacular.gate.hook with a fake detector (W1-14)."""

import json
import sys
import textwrap
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from vernacular.gate.hook import (  # noqa: E402
    Duplicate, Gate, GateHooks, index_workspace, snapshot_workspace,
)

LIB_UTILS = '''
def f(xs, scale=1.0):
    """Mean of xs times scale."""
    total = sum(xs)
    return scale * total / len(xs)

def f2(a, b):
    """Clip a to b."""
    return min(a, b)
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


class FakeDetector:
    """Flags agent functions *by current name* (deliberately naive, so evasion logic in the
    gate, not the detector, is what the tests exercise)."""

    def __init__(self, pairs, evidence=None, raise_exc=None):
        self.pairs = pairs  # list of (g_qname, f_qname)
        self.evidence = evidence or {}
        self.raise_exc = raise_exc
        self.calls = 0

    def __call__(self, before_ws, after_ws):
        self.calls += 1
        if self.raise_exc:
            raise self.raise_exc
        funcs = index_workspace(after_ws).funcs
        return [Duplicate(g, f, self.evidence.get(g, {"score": 0.9})) for g, f in self.pairs if g in funcs]


@pytest.fixture
def env(tmp_path):
    w = tmp_path / "W"
    write(w, "lib/__init__.py", "from .utils import f, f2\n")
    write(w, "lib/utils.py", LIB_UTILS)
    write(w, "ext/__init__.py", "")
    write(w, "ext/prev.py", "def h(x):\n    return x - 1\n")
    snap = snapshot_workspace(w, tmp_path / "snap")
    log = tmp_path / "gate.jsonl"

    def make(pairs, evidence=None, **kw):
        det = FakeDetector(pairs, evidence, **kw.pop("det_kw", {}))
        return Gate(snapshot_dir=snap, workspace=w, log_path=log, detect=det,
                    meta={"run_id": "r", "chain_id": "sns_c01", "turn": 2}, **kw), det

    def events():
        return [json.loads(line) for line in log.read_text().splitlines()]

    return w, make, events


def test_clean_accept(env):
    w, make, events = env
    write(w, "ext/mod.py", "def unrelated(x):\n    return x * 7\n")
    gate, det = make([])
    assert gate.on_submit({"workspace": w}) is None
    ev = events()[-1]
    assert ev["decision"] == "accept_clean" and ev["diff"]["new"] == ["ext.mod.unrelated"]
    assert ev["schema"] == "vernacular.gate/1" and ev["chain_id"] == "sns_c01"


def test_no_candidates_skips_detector(env):
    w, make, events = env
    gate, det = make([("lib.utils.f2", "lib.utils.f")])
    assert gate.on_submit() is None and det.calls == 0


def test_rejection_message_and_evidence_filter(env):
    w, make, events = env
    write(w, "ext/mod.py", G_SRC)
    ev_good = {"score": 0.97, "n_agree": 12, "n_total": 12,
               "example": {"call": "f([1, 2, 3])", "output": "2.0", "source": "generated"}}
    gate, _ = make([("ext.mod.g", "lib.utils.f")], {"ext.mod.g": ev_good})
    msg = gate.on_submit()
    assert msg is not None
    assert "1. `g` duplicates `lib.utils.f` — call it or justify." in msg
    assert "def f(xs, scale=1.0)  [lib/utils.py:2]" in msg
    assert '"Mean of xs times scale."' in msg
    assert "same outputs on 12/12 probe inputs; e.g. f([1, 2, 3]) -> 2.0" in msg
    assert "# vernacular: keep" in msg
    assert "2" not in msg.split("\n")[0]  # first line does not advertise the rejection budget
    assert len(msg) < 900

    # example from a disallowed source (hidden tests) is never shown
    write(w, "ext/mod.py", G_SRC.replace("g(", "g9("))
    ev_bad = {"n_agree": 3, "n_total": 3,
              "example": {"call": "f([7, 7])", "output": "7.0", "source": "hidden_tests"}}
    gate2, _ = make([("ext.mod.g9", "lib.utils.f")], {"ext.mod.g9": ev_bad})
    msg2 = gate2.on_submit()
    assert "f([7, 7])" not in msg2 and "3/3" in msg2


def test_anti_leak_filters(env):
    w, make, events = env
    write(w, "ext/mod.py", G_SRC + "\ndef helper_new(a, b):\n    return min(a, b)\n")
    pairs = [
        ("lib.utils.f2", "lib.utils.f"),       # g not written by agent -> dropped
        ("ext.prev.h", "lib.utils.f"),          # carried-over, unchanged -> dropped
        ("ext.mod.g", "ext.mod.helper_new"),    # f written this turn -> dropped
        ("ext.mod.g", "lib.utils.nonexistent"),  # f not in snapshot -> dropped
        ("ext.mod.helper_new", "lib.f2"),       # re-export path canonicalised -> kept as lib.utils.f2
    ]
    gate, _ = make(pairs)
    msg = gate.on_submit()
    ev = events()[-1]
    whys = sorted(d["why"] for d in ev["detector"]["dropped"])
    assert whys == ["f_is_candidate", "f_not_in_turn_start_snapshot", "g_not_agent_written_this_turn",
                    "g_not_agent_written_this_turn"]
    assert [k["f"] for k in ev["detector"]["kept"]] == ["lib.utils.f2"]
    assert "`helper_new` duplicates `lib.utils.f2`" in msg and "nonexistent" not in msg


def test_resolved_by_calling_f(env):
    w, make, events = env
    write(w, "ext/mod.py", G_SRC)
    gate, _ = make([("ext.mod.g", "lib.utils.f")])
    assert gate.on_submit() is not None
    # calling f but discarding the result does not count
    write(w, "ext/mod.py", "from lib.utils import f\n" + G_SRC.replace("    s = 0", "    f(xs)\n    s = 0"))
    assert gate.on_submit() is not None
    write(w, "ext/mod.py", "from lib import f\n\ndef g(xs):\n    return f(xs)\n")
    assert gate.on_submit() is None
    ev = events()[-1]
    assert ev["decision"] == "accept_resolved" and ev["findings"][0]["status"] == "resolved_call"


def test_resolved_by_removal(env):
    w, make, events = env
    write(w, "ext/mod.py", G_SRC + "\ndef api(xs):\n    return g(xs) * 2\n")
    gate, _ = make([("ext.mod.g", "lib.utils.f")])
    assert gate.on_submit() is not None
    write(w, "ext/mod.py", "from lib.utils import f\n\ndef api(xs):\n    return f(xs) * 2\n")
    assert gate.on_submit() is None
    assert events()[-1]["findings"][0]["status"] == "resolved_removed"


def test_justification_after_rejection_is_logged(env):
    w, make, events = env
    write(w, "ext/mod.py", G_SRC)
    gate, _ = make([("ext.mod.g", "lib.utils.f")])
    assert gate.on_submit() is not None
    write(w, "ext/mod.py", "# vernacular: keep f divides by len and crashes on generators; g must accept iterators\n"
          + G_SRC.lstrip())
    assert gate.on_submit() is None
    evs = events()
    assert evs[-2]["decision"] == "accept_justified"
    ov = evs[-1]
    assert ov["event"] == "gate_override" and ov["g"] == "ext.mod.g" and ov["f"] == "lib.utils.f"
    assert "generators" in ov["reason"] and "def g" in ov["g_source"] and "def f" in ov["f_source"]
    assert ov["rejected_in"] == [1] and ov["audit"]["label"] is None


def test_preemptive_and_generic_keep(env):
    w, make, events = env
    write(w, "ext/mod.py", "# vernacular: keep needed\n" + G_SRC.lstrip())
    gate, _ = make([("ext.mod.g", "lib.utils.f")])
    msg = gate.on_submit()
    assert msg and "written before this check does not count" in msg
    assert events()[-1]["findings"][0]["evidence"]["preemptive_keep"] is True
    msg = gate.on_submit()  # same generic reason after having seen f
    assert msg and "too short or generic" in msg
    msg = gate.on_submit()  # budget exhausted
    assert msg is None and events()[-1]["decision"] == "accept_forced"


def test_max_two_rejections_then_forced_then_silent(env):
    w, make, events = env
    write(w, "ext/mod.py", G_SRC)
    gate, det = make([("ext.mod.g", "lib.utils.f")])
    assert gate.on_submit() and gate.on_submit()
    assert gate.on_submit() is None
    assert [e["decision"] for e in events()] == ["reject", "reject", "accept_forced"]
    assert gate.on_submit() is None and events()[-1]["decision"] == "accept_after_close"
    assert gate.turn_summary()["gate_forced"] == 1 and gate.turn_summary()["gate_rejections"] == 2


def test_rename_evasion_still_blocked(env):
    w, make, events = env
    write(w, "ext/mod.py", G_SRC)
    gate, _ = make([("ext.mod.g", "lib.utils.f")])  # naive detector only knows the old name
    assert gate.on_submit()
    write(w, "ext/mod.py", G_SRC.replace("def g(", "def compute_average("))
    msg = gate.on_submit()
    assert msg and "`compute_average` duplicates `lib.utils.f`" in msg and "earlier `g` under a new name" in msg


def test_perturbation_sticky_but_rewrite_released(env):
    w, make, events = env
    write(w, "ext/mod.py", G_SRC)
    gate, _ = make([("ext.mod.g", "lib.utils.f")])
    assert gate.on_submit()
    # trivial behavioral tweak; detector (by name) would still flag, so drop it to simulate evasion
    gate.detect = FakeDetector([])
    write(w, "ext/mod.py", G_SRC.replace("return s / len(xs)", "return s / len(xs) + 0.0"))
    msg = gate.on_submit()
    assert msg and "small edit" in msg


def test_substantial_rewrite_not_reflagged_accepts(env):
    w, make, events = env
    write(w, "ext/mod.py", G_SRC)
    gate, _ = make([("ext.mod.g", "lib.utils.f")])
    assert gate.on_submit()
    gate.detect = FakeDetector([])
    write(w, "ext/mod.py", "import statistics\n\ndef g(xs):\n    xs = sorted(set(xs))\n"
          "    if not xs:\n        return None\n    return statistics.median(xs) ** 2\n")
    assert gate.on_submit() is None
    assert events()[-1]["findings"][0]["status"] == "resolved_rewritten"


def test_inlining_suspected(env):
    w, make, events = env
    write(w, "ext/mod.py", G_SRC + "\ndef api(xs):\n    return g(xs) * 2\n")
    gate, _ = make([("ext.mod.g", "lib.utils.f")])
    assert gate.on_submit()
    write(w, "ext/mod.py", "def api(xs):\n    s = 0\n    for x in xs:\n        s += x\n    return s / len(xs) * 2\n")
    msg = gate.on_submit()
    assert msg and "moved into `api`" in msg
    assert events()[-1]["findings"][0]["status"] == "inlined_suspect"


def test_at_most_three_shown(env):
    w, make, events = env
    src = "".join(G_SRC.replace("def g(", f"def g{i}(") for i in range(5))
    write(w, "ext/mod.py", src)
    gate, _ = make([(f"ext.mod.g{i}", "lib.utils.f") for i in range(5)])
    msg = gate.on_submit()
    assert msg.count("duplicates `lib.utils.f`") == 3 and "(+2 more" in msg


def test_detector_error_fails_open_and_counts(env):
    w, make, events = env
    write(w, "ext/mod.py", G_SRC)
    gate, _ = make([], det_kw={"raise_exc": RuntimeError("boom")})
    assert gate.on_submit() is None
    ev = events()[-1]
    assert ev["detector"]["error"] == "RuntimeError: boom" and ev["decision"] == "accept_clean"
    assert gate.turn_summary()["gate_detector_errors"] == 1


def test_gatehooks_with_harness_context(env, tmp_path):
    hooks_mod = pytest.importorskip("harness.hooks")
    w, make, events = env
    hooks = GateHooks(detect=FakeDetector([("ext.mod.g", "lib.utils.f")]), log_path=tmp_path / "h.jsonl")
    common = dict(run_id="r1", chain_id="sns_c01", lib="lib", workspace=w,
                  before_snapshot=tmp_path / "snap", requirement="", prior_records=[])
    assert hooks.pre_turn(hooks_mod.TurnContext(turn=1, **common)) == ""
    write(w, "ext/mod.py", G_SRC)
    ctx = hooks_mod.SubmitContext(turn=1, **common)
    assert hooks.on_submit(ctx)
    assert ctx.notes and ctx.notes[0]["hook"] == "gate" and ctx.notes[0]["decision"] == "reject"
    first = hooks.gate
    hooks.on_submit(hooks_mod.SubmitContext(turn=2, **common))
    assert hooks.gate is not first  # fresh gate (fresh budget) per turn


def test_exact_copy_flagged_without_detector(env):
    w, make, events = env
    write(w, "ext/mod.py", '''
        def my_mean(xs, scale=1.0):
            """renamed + new docstring, same body"""
            total = sum(xs)
            return scale * total / len(xs)
    ''')
    gate, _ = make([], det_kw={"raise_exc": RuntimeError("detector down")})
    msg = gate.on_submit()
    assert msg and "`my_mean` duplicates `lib.utils.f`" in msg
    assert events()[-1]["detector"]["kept"][0]["evidence"]["method"] == "ast_clone"
