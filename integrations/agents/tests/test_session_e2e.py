"""One fake Claude Code session end to end, every step through the installed hook commands:
SessionStart -> prompt (Map shown) -> agent writes a duplicate -> Stop blocked -> agent follows the
message and calls the existing function -> Stop allowed -> the change is committed past the
pre-commit hook."""
import json

from conftest import DUPLICATE, FIXED, git, init, out_json, run_command


def test_fake_session(repo):
    init(repo, "claude-code", "pre-commit")
    s = json.loads((repo / ".claude" / "settings.local.json").read_text())["hooks"]
    cmd = {ev: s[ev][0]["hooks"][0]["command"] for ev in s}

    def fire(event, **kw):
        p = run_command(cmd[event], {"session_id": "e2e", "cwd": str(repo), "hook_event_name": event, **kw},
                        cwd=repo, CLAUDE_PROJECT_DIR=str(repo))
        assert p.returncode == 0, p.stderr
        return out_json(p)

    # 1. session starts
    assert "additionalContext" in fire("SessionStart", source="startup")["hookSpecificOutput"]
    # 2. user prompt: the Map lists the existing helper
    ctx = fire("UserPromptSubmit", prompt="Write pkg/report.py: a report() with the mean and count of a list "
                                          "of numbers")["hookSpecificOutput"]["additionalContext"]
    assert "pkg.stats.mean_of" in ctx
    # 3. the agent ignores it and writes its own mean
    (repo / "pkg" / "report.py").write_text(DUPLICATE)
    # 4. Stop: blocked with the Gate's message
    out = fire("Stop", stop_hook_active=False, last_assistant_message="Added report().")
    assert out["decision"] == "block" and "duplicates `pkg.stats.mean_of`" in out["reason"]
    # 5. the agent follows the message
    (repo / "pkg" / "report.py").write_text(FIXED)
    # 6. Stop again (Claude Code sets stop_hook_active on the continuation): allowed
    assert fire("Stop", stop_hook_active=True, last_assistant_message="Now calls mean_of.") == {}
    # 7. the commit goes through the pre-commit hook
    git(repo, "add", "-A")
    c = git(repo, "commit", "-qm", "report", check=False)
    assert c.returncode == 0, c.stderr
