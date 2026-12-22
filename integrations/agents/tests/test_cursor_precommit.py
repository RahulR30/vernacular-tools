"""Cursor hooks (stdin JSON -> followup_message) and the generic git pre-commit hook."""
import json

from conftest import DUPLICATE, FIXED, NEW_CODE, git, init, out_json, run_command


def cursor_cmd(repo, event):
    data = json.loads((repo / ".cursor" / "hooks.json").read_text())
    assert data["version"] == 1
    (h,) = [h for h in data["hooks"][event] if "vernacular_cli.py" in h["command"]]
    return h["command"]


def cfire(repo, event, **kw):
    p = run_command(cursor_cmd(repo, event),
                    {"conversation_id": "c1", "generation_id": "g1", "hook_event_name": event,
                     "workspace_roots": [str(repo)], **kw}, cwd=repo)
    assert p.returncode == 0, p.stderr
    return out_json(p)


def test_cursor_stop_followup_then_allow(repo):
    (repo / ".cursor").mkdir()
    (repo / ".cursor" / "hooks.json").write_text(json.dumps(
        {"version": 1, "hooks": {"afterFileEdit": [{"command": "./format.sh"}]}}))
    init(repo, "cursor")
    data = json.loads((repo / ".cursor" / "hooks.json").read_text())
    assert data["hooks"]["afterFileEdit"] == [{"command": "./format.sh"}]
    assert {"sessionStart", "beforeSubmitPrompt", "stop"} <= set(data["hooks"])

    assert cfire(repo, "sessionStart") == {}
    assert cfire(repo, "beforeSubmitPrompt", prompt="add a report with the mean") == {"continue": True}
    (repo / "pkg" / "report.py").write_text(DUPLICATE)
    out = cfire(repo, "stop", status="completed", loop_count=0)
    assert "duplicates `pkg.stats.mean_of`" in out["followup_message"]
    (repo / "pkg" / "report.py").write_text(FIXED)
    assert cfire(repo, "stop", status="completed", loop_count=1) == {}


def test_cursor_aborted_turn_is_not_checked(repo):
    init(repo, "cursor")
    cfire(repo, "beforeSubmitPrompt", prompt="x")
    (repo / "pkg" / "report.py").write_text(DUPLICATE)
    assert cfire(repo, "stop", status="aborted", loop_count=0) == {}


def test_precommit_blocks_duplicate_then_allows_fix(repo):
    init(repo, "pre-commit")
    (repo / "pkg" / "report.py").write_text(DUPLICATE)
    git(repo, "add", "-A")
    c = git(repo, "commit", "-qm", "dup", check=False)
    assert c.returncode != 0
    assert "commit blocked (1/2" in c.stderr and "duplicates `pkg.stats.mean_of`" in c.stderr
    (repo / "pkg" / "report.py").write_text(FIXED)
    git(repo, "add", "-A")
    c = git(repo, "commit", "-qm", "fixed", check=False)
    assert c.returncode == 0, c.stderr


def test_precommit_budget_and_new_code(repo):
    init(repo, "pre-commit")
    (repo / "pkg" / "report.py").write_text(DUPLICATE)
    git(repo, "add", "-A")
    rcs = [git(repo, "commit", "-qm", "dup", check=False).returncode for _ in range(3)]
    assert rcs[0] != 0 and rcs[1] != 0 and rcs[2] == 0   # third attempt on the same HEAD goes through
    (repo / "pkg" / "scale.py").write_text(NEW_CODE)
    git(repo, "add", "-A")
    assert git(repo, "commit", "-qm", "new", check=False).returncode == 0


def test_precommit_does_not_clobber_existing_hook(repo):
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\nexit 0\n")
    from conftest import cli
    p = cli(repo, "init", "--agent", "pre-commit")
    assert "already exists" in p.stdout and hook.read_text() == "#!/bin/sh\nexit 0\n"
    assert (repo / ".git" / "hooks" / "pre-commit.vernacular").is_file()
