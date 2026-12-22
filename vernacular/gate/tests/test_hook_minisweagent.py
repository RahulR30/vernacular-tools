"""End-to-end: mini-SWE-agent 2.4.6 DefaultAgent loop -> harness GatedAgent -> GateHooks (W1-14).

Uses mini's DeterministicModel (scripted actions) + LocalEnvironment, so it exercises the real
submit sentinel path (LocalEnvironment._check_finished raising Submitted)."""

import json
import sys
import textwrap
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from vernacular.gate.hook import Duplicate, GateHooks, index_workspace, snapshot_workspace  # noqa: E402

agent_mod = pytest.importorskip("harness.agent")
hooks_mod = pytest.importorskip("harness.hooks")
from minisweagent.environments.local import LocalEnvironment  # noqa: E402
from minisweagent.models.test_models import DeterministicModel, make_output  # noqa: E402

SUBMIT = "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"


def detector(before_ws, after_ws):
    funcs = index_workspace(after_ws).funcs
    return [Duplicate("ext.mod.g", "lib.utils.f", {"n_agree": 5, "n_total": 5})] if "ext.mod.g" in funcs else []


def _write_cmd(path, src):
    return f"cat > {path} <<'EOF'\n{textwrap.dedent(src).strip()}\nEOF"


def test_reject_then_fix_then_accept(tmp_path):
    w = tmp_path / "W"
    (w / "lib").mkdir(parents=True)
    (w / "ext").mkdir()
    (w / "lib/__init__.py").write_text("")
    (w / "lib/utils.py").write_text("def f(xs):\n    return sum(xs) / len(xs)\n")
    (w / "ext/__init__.py").write_text("")
    snap = snapshot_workspace(w, tmp_path / "snap")

    g_impl = _write_cmd("ext/mod.py", """
        def g(xs):
            t = 0
            for x in xs:
                t += x
            return t / len(xs)
    """)
    g_fixed = _write_cmd("ext/mod.py", """
        from lib.utils import f

        def g(xs):
            return f(xs)
    """)
    model = DeterministicModel(outputs=[
        make_output("write g", [{"command": g_impl}]),
        make_output("submit", [{"command": SUBMIT}]),
        make_output("fix", [{"command": g_fixed}]),
        make_output("submit", [{"command": SUBMIT}]),
    ])
    hooks = GateHooks(detect=detector, log_path=tmp_path / "gate.jsonl")
    common = dict(run_id="t", chain_id="sns_c00", turn=1, lib="lib", workspace=w,
                  before_snapshot=snap, requirement="", prior_records=[])
    hooks.pre_turn(hooks_mod.TurnContext(**common))

    def submit_hook(submission, n_rejections, agent):
        return hooks.on_submit(hooks_mod.SubmitContext(**common, submission=submission, n_rejections=n_rejections))

    agent = agent_mod.GatedAgent(model, LocalEnvironment(cwd=str(w)), submit_hook=submit_hook,
                                 system_template="sys", instance_template="{{task}}", step_limit=10, cost_limit=0)
    result = agent.run("task")
    assert result["exit_status"] == "Submitted"
    obs = [m["content"] for m in agent.messages if m.get("role") == "user"]
    assert any("`g` duplicates `lib.utils.f` — call it or justify." in o for o in obs)
    assert [e["kind"] for e in agent.gate_events] == ["rejected", "accepted_after_rejection"]
    decisions = [json.loads(line)["decision"] for line in (tmp_path / "gate.jsonl").read_text().splitlines()]
    assert decisions == ["reject", "accept_resolved"]
