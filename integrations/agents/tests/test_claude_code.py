"""Claude Code hooks, run from the installed .claude/settings.local.json with documented stdin JSON."""
import json
from pathlib import Path

from conftest import DUPLICATE, FIXED, NEW_CODE, cli, init, out_json, run_command


def settings(repo: Path) -> dict:
    return json.loads((repo / ".claude" / "settings.local.json").read_text())


def hook_cmd(repo: Path, event: str) -> str:
    groups = settings(repo)["hooks"][event]
    ours = [h for g in groups for h in g["hooks"] if "vernacular_cli.py" in h["command"]]
    assert len(ours) == 1
    return ours[0]["command"]


def payload(repo: Path, event: str, sid: str = "s1", **kw) -> dict:
    base = {"session_id": sid, "transcript_path": str(repo / "t.jsonl"), "cwd": str(repo),
            "permission_mode": "default", "hook_event_name": event}
    return {**base, **kw}


def fire(repo: Path, event: str, **kw):
    return run_command(hook_cmd(repo, event), payload(repo, event, **kw), cwd=repo, CLAUDE_PROJECT_DIR=str(repo))


def test_install_merges_and_is_idempotent(repo):
    (repo / ".claude").mkdir()
    (repo / ".claude" / "settings.local.json").write_text(json.dumps(
        {"permissions": {"allow": ["Bash(ls)"]},
         "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo mine"}]}]}}))
    init(repo, "claude-code")
    init(repo, "claude-code")   # re-running does not duplicate entries
    s = settings(repo)
    assert s["permissions"] == {"allow": ["Bash(ls)"]}
    assert set(s["hooks"]) == {"SessionStart", "UserPromptSubmit", "Stop"}
    stop_cmds = [h["command"] for g in s["hooks"]["Stop"] for h in g["hooks"]]
    assert stop_cmds[0] == "echo mine" and len(stop_cmds) == 2
    for event in ("SessionStart", "UserPromptSubmit", "Stop"):
        h = [h for g in s["hooks"][event] for h in g["hooks"] if "vernacular" in h["command"]][0]
        assert h["type"] == "command" and isinstance(h["timeout"], int)
    cli(repo, "uninstall", check=True)
    s = settings(repo)
    assert s["hooks"] == {"Stop": [{"hooks": [{"type": "command", "command": "echo mine"}]}]}


def test_shared_writes_project_settings(repo):
    cli(repo, "init", "--agent", "claude-code", "--shared", check=True)
    assert "Stop" in json.loads((repo / ".claude" / "settings.json").read_text())["hooks"]


def test_session_start_snapshots_and_adds_context(repo):
    init(repo, "claude-code")
    p = fire(repo, "SessionStart", source="startup", model="claude-x")
    assert p.returncode == 0, p.stderr
    out = out_json(p)["hookSpecificOutput"]
    assert out["hookEventName"] == "SessionStart" and "vernacular: keep" in out["additionalContext"]
    snap = repo / ".vernacular" / "sessions" / "claude-code-s1" / "session_snapshot"
    assert (snap / "pkg" / "stats.py").is_file()


def test_prompt_injects_map(repo):
    init(repo, "claude-code")
    p = fire(repo, "UserPromptSubmit", prompt="Add a report with the mean of a list of numbers")
    assert p.returncode == 0, p.stderr
    out = out_json(p)["hookSpecificOutput"]
    assert out["hookEventName"] == "UserPromptSubmit"
    assert "pkg.stats.mean_of" in out["additionalContext"] and "pkg/stats.py:" in out["additionalContext"]
    assert (repo / ".vernacular" / "sessions" / "claude-code-s1" / "turn" / "snapshot" / "pkg" / "stats.py").is_file()
    short = fire(repo, "UserPromptSubmit", prompt="yes please")
    assert short.returncode == 0 and short.stdout.strip() == ""


def test_stop_blocks_duplicate_with_reason(repo):
    init(repo, "claude-code")
    fire(repo, "UserPromptSubmit", prompt="Add a report with the mean of a list of numbers")
    (repo / "pkg" / "report.py").write_text(DUPLICATE)
    p = fire(repo, "Stop", stop_hook_active=False, last_assistant_message="done")
    assert p.returncode == 0, p.stderr
    out = out_json(p)
    assert out["decision"] == "block"
    assert "`average` duplicates `pkg.stats.mean_of` — call it or justify" in out["reason"]


def test_stop_allows_new_code_and_uninitialized_repo(repo, tmp_path):
    init(repo, "claude-code")
    fire(repo, "UserPromptSubmit", prompt="Add a scaling helper for lists of numbers")
    (repo / "pkg" / "scale.py").write_text(NEW_CODE)
    p = fire(repo, "Stop", stop_hook_active=False)
    assert p.returncode == 0 and p.stdout.strip() == "", p.stdout + p.stderr
    # a repo without `vernacular init`: hooks are silent no-ops
    other = tmp_path / "other"
    other.mkdir()
    p = run_command(hook_cmd(repo, "Stop"), payload(other, "Stop"), cwd=other, CLAUDE_PROJECT_DIR=str(other))
    assert p.returncode == 0 and p.stdout.strip() == ""


def test_stop_respects_two_rejections_per_turn(repo):
    init(repo, "claude-code")
    fire(repo, "UserPromptSubmit", prompt="Add a report with the mean of a list of numbers")
    (repo / "pkg" / "report.py").write_text(DUPLICATE)
    first = out_json(fire(repo, "Stop", stop_hook_active=False))
    second = out_json(fire(repo, "Stop", stop_hook_active=True))
    third = fire(repo, "Stop", stop_hook_active=True)
    assert first["decision"] == "block" and second["decision"] == "block"
    assert "unchanged since the last check" in second["reason"]
    assert third.returncode == 0 and third.stdout.strip() == ""   # budget spent: accept
    # next prompt = new turn: fresh budget, and the accepted code is now the baseline
    fire(repo, "UserPromptSubmit", prompt="Now also add a scaling helper for numbers")
    assert fire(repo, "Stop", stop_hook_active=False).stdout.strip() == ""


def test_stop_hook_active_without_state_never_blocks(repo):
    init(repo, "claude-code")
    fire(repo, "UserPromptSubmit", prompt="Add a report with the mean of a list of numbers")
    (repo / "pkg" / "report.py").write_text(DUPLICATE)
    p = fire(repo, "Stop", stop_hook_active=True)   # another stop hook made Claude continue
    assert p.returncode == 0 and p.stdout.strip() == ""


def test_keep_justification_is_accepted_after_rejection(repo):
    init(repo, "claude-code")
    fire(repo, "UserPromptSubmit", prompt="Add a report with the mean of a list of numbers")
    (repo / "pkg" / "report.py").write_text(DUPLICATE)
    assert out_json(fire(repo, "Stop"))["decision"] == "block"
    (repo / "pkg" / "report.py").write_text(DUPLICATE.replace(
        "def average", "# vernacular: keep accumulates in float to avoid integer overflow on numpy ints\ndef average"))
    p = fire(repo, "Stop", stop_hook_active=True)
    assert p.returncode == 0 and p.stdout.strip() == "", p.stdout


def test_stop_after_fix_is_allowed(repo):
    init(repo, "claude-code")
    fire(repo, "UserPromptSubmit", prompt="Add a report with the mean of a list of numbers")
    (repo / "pkg" / "report.py").write_text(DUPLICATE)
    assert out_json(fire(repo, "Stop"))["decision"] == "block"
    (repo / "pkg" / "report.py").write_text(FIXED)
    assert fire(repo, "Stop", stop_hook_active=True).stdout.strip() == ""
    log = (repo / ".vernacular" / "gate.jsonl").read_text().splitlines()
    assert [json.loads(line)["decision"] for line in log][-2:] == ["reject", "accept_resolved"]
