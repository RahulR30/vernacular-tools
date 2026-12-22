"""Offline, deterministic tests for vernacular.audit on small synthetic git repos built in tmp dirs."""
import json
import os
import subprocess
import textwrap

import pytest

from vernacular.audit import core, render, scan
from vernacular.audit.__main__ import main

PARSE = '''
def parse_config(path, defaults=None):
    result = dict(defaults or {})
    with open(path) as fh:
        for raw in fh:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            key, _, value = line.partition("=")
            result[key.strip().lower()] = value.strip()
    return result
'''

# the same function with renamed identifiers: an agent "rewrote" parse_config
LOAD = '''
def load_settings(filename, base=None):
    out = dict(base or {})
    with open(filename) as handle:
        for raw in handle:
            entry = raw.strip()
            if not entry or entry.startswith("#"):
                continue
            name, _, val = entry.partition("=")
            out[name.strip().lower()] = val.strip()
    return out
'''

UNIQUE = '''
def fibonacci_table(n, start=(0, 1), modulus=None):
    a, b = start
    table = []
    for i in range(n):
        table.append(a)
        a, b = b, a + b
        if modulus:
            a, b = a % modulus, b % modulus
    return {"n": n, "values": table, "sum": sum(table)}
'''

TWIN_A = '''
def render_row(cells, width=12, sep=" | "):
    parts = []
    for cell in cells:
        text = str(cell)
        if len(text) > width:
            text = text[: width - 1] + "~"
        parts.append(text.ljust(width))
    return sep.join(parts).rstrip() + "\\n"
'''

TWIN_B = TWIN_A.replace("render_row", "format_line").replace("parts", "chunks")

INTRA_1 = '''
def score_alpha(items, weight=2.0):
    total = 0.0
    for idx, item in enumerate(items):
        if item is None:
            continue
        total += weight * float(item) / (idx + 1)
    return round(total, 3)
'''
INTRA_2 = INTRA_1.replace("score_alpha", "score_beta").replace("total", "acc")

MATHY = '''
def weighted_median(values, weights):
    pairs = sorted(zip(values, weights))
    half = sum(weights) / 2.0
    run = 0.0
    for v, w in pairs:
        run += w
        if run >= half:
            return v
    raise ValueError("empty input: no median for %r" % (values,))


def tiny(x):
    return x
'''

TINY = '''
def tiny_fmt(x):
    return str(x)
'''

# planted files that would leave a marker if anything from the repo were ever executed or imported
PLANT = '''
import pathlib
pathlib.Path(__file__).with_name("EXECUTED").write_text("x")
''' + UNIQUE.replace("fibonacci_table", "planted_fn")


def run(cwd, *args, env=None):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                   env={**os.environ, **(env or {}), "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"})


def commit(repo, date, msg, files=None, delete=(), author=("Hu Man", "hu@example.com")):
    for p, s in (files or {}).items():
        full = os.path.join(repo, p)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w") as f:
            f.write(textwrap.dedent(s))
    for p in delete:
        os.remove(os.path.join(repo, p))
    run(repo, "add", "-A")
    env = {"GIT_AUTHOR_DATE": date + "T12:00:00+00:00", "GIT_COMMITTER_DATE": date + "T12:00:00+00:00",
           "GIT_AUTHOR_NAME": author[0], "GIT_AUTHOR_EMAIL": author[1],
           "GIT_COMMITTER_NAME": author[0], "GIT_COMMITTER_EMAIL": author[1]}
    run(repo, "commit", "-q", "-m", msg, env=env)


@pytest.fixture(scope="module")
def synth(tmp_path_factory):
    repo = str(tmp_path_factory.mktemp("synth"))
    run(repo, "init", "-q", "-b", "main")
    # before the window: parse_config, a twin pair (render_row / format_line), a unique function
    commit(repo, "2025-01-10", "initial", {"pkg/config.py": PARSE, "pkg/table.py": TWIN_A, "pkg/other.py": TWIN_B,
                                            "pkg/fib.py": UNIQUE, "pkg/fmt.py": TINY, "setup.py": PLANT, "pkg/conftest.py": PLANT})
    # window starts 2025-08-01
    commit(repo, "2025-09-03", "Add math helpers", {"pkg/mathy.py": MATHY})
    # agent (Claude via trailer) re-implements parse_config under another name: the reuse miss
    commit(repo, "2025-10-05", "Add settings loader\n\nCo-authored-by: Claude <noreply@anthropic.com>",
           {"pkg/settings.py": LOAD})
    # agent (Copilot as author) moves format_line into another module: a move, not a miss
    commit(repo, "2025-11-07", "Move format_line", {"pkg/fmt.py": TINY + "\n" + TWIN_B}, delete=["pkg/other.py"],
           author=("Copilot", "198982749+Copilot@users.noreply.github.com"))
    # human adds two near-identical functions in one change
    commit(repo, "2025-12-09", "Add scores", {"pkg/scores.py": INTRA_1 + "\n" + INTRA_2})
    # a copy inside tests is ignored
    commit(repo, "2026-01-11", "tests", {"tests/test_cfg.py": LOAD.replace("load_settings", "helper")})
    # a dependency bot commit is excluded from the denominator
    commit(repo, "2026-02-01", "Bump foo", {"requirements.txt": "foo==2\n"},
           author=("dependabot[bot]", "49699333+dependabot[bot]@users.noreply.github.com"))
    return repo


@pytest.fixture(scope="module")
def result(synth):
    return scan.audit_repo(synth, since="2025-08-01", log=lambda *a: None, today="2026-03-01")


def test_agent_identity_rules():
    assert core.agent_of("Copilot", "x@users.noreply.github.com", "", "", "msg") == "copilot"
    assert core.agent_of("A", "a@b", "", "", "x\n\nCo-authored-by: Claude <noreply@anthropic.com>") == "trailer:anthropic"
    assert core.agent_of("dependabot[bot]", "", "", "", "Bump") == "bot"
    assert core.agent_of("Jane", "jane@x", "", "", "plain message") == ""
    assert core.agent_family("trailer:anthropic") == "Claude"
    assert core.agent_family("devin-ai-integration[bot]") == "Devin"
    assert core.agent_family("body", "🤖 Generated with [Claude Code](https://claude.com)") == "Claude"
    assert core.agent_family("chatgpt-codex-connector") == "Codex"


def test_commit_shares(result):
    c = result["commits"]
    assert c["total"] == 6            # 2025-09 .. 2026-02
    assert c["bots"] == 1
    assert c["nonbot"] == 5
    assert c["agent"] == 2
    assert c["by_agent"] == {"Claude": 1, "Copilot": 1}
    assert c["agent_share"] == pytest.approx(0.4)


def test_clone_groups(result):
    code = result["code"]
    # parse_config~load_settings, render_row~format_line, score_alpha~score_beta
    assert code["groups"] == 3
    assert code["members"] == 6
    paths = {m["path"] for g in result["top_groups"] for m in g["members"]}
    assert not any(p.startswith("tests/") or p.endswith(("setup.py", "conftest.py")) for p in paths)


def test_reuse_miss_detected_and_move_ignored(result):
    ru = result["reuse"]
    agent = [m for m in ru["list"] if m["cls"] == "agent"]
    assert [(m["q"], m["other_q"], m["family"]) for m in agent] == [("load_settings", "parse_config", "Claude")]
    assert agent[0]["r"] >= 0.8
    assert ru["misses_found"].get("human", 0) == 0
    assert ru["intra_commit_copies_est"].get("human") == 2   # score_alpha and score_beta
    assert ru["new_functions_est"]["agent"] == 1             # the move does not count as new


def test_authorship_split(result):
    a = result["authorship"]
    assert a["agent"]["functions_est"] == 2       # load_settings, format_line (moved by Copilot)
    assert a["agent"]["pct_in_groups"] == 100.0
    assert a["human"]["functions_est"] == 3       # weighted_median, score_alpha, score_beta
    assert a["human"]["pct_in_groups"] == pytest.approx(200 / 3, abs=0.01)
    assert a["older"]["functions_est"] == 3       # parse_config, render_row, fibonacci_table
    gi = result["trend"]["groups_introduced"]
    assert gi == {"2025-10": {"agent": 1}, "2025-11": {"agent": 1}, "2025-12": {"human": 1}}


def test_static_only_and_self_contained_outputs(synth, tmp_path):
    out = tmp_path / "r" / "report.html"
    res = main([synth, "--since", "2025-08-01", "--out", str(out), "-q"])
    assert not os.path.exists(os.path.join(synth, "EXECUTED"))
    assert not os.path.exists(os.path.join(synth, "pkg", "EXECUTED"))
    h = out.read_text()
    assert "<script" not in h.lower() and "<link" not in h.lower() and "@import" not in h
    assert "prefers-color-scheme: dark" in h
    assert "load_settings" in h and "parse_config" in h
    j = json.loads((tmp_path / "r" / "report.json").read_text())
    assert j["reuse"]["misses_found"]["agent"] == 1
    md = (tmp_path / "r" / "report.md").read_text()
    assert md.startswith("# Agent reuse audit")
    assert res["cost"]["loc"] == 10


def test_links_for_github_remote(result):
    r = dict(result, repo=dict(result["repo"], web="https://github.com/o/r"))
    h = render.render_html(r)
    assert "https://github.com/o/r/blob/" in h and "#L" in h


def test_deterministic(synth):
    a = scan.audit_repo(synth, since="2025-08-01", log=lambda *x: None, today="2026-03-01")
    b = scan.audit_repo(synth, since="2025-08-01", log=lambda *x: None, today="2026-03-01")
    assert json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)


def test_parse_blame_porcelain():
    sha = "a" * 40
    out = f"{sha} 1 1 2\nauthor X\nauthor-time 1700000000\nboundary\nfilename f.py\n\tline1\n{sha} 2 2\n\tline2\n"
    ls, times, bnd = scan.parse_blame(out)
    assert ls == {1: sha, 2: sha} and times[sha] == 1700000000 and bnd == {sha}


def test_sync_async_twin_pattern():
    from vernacular.audit.render import pattern_of
    twin = "sync/async twin"
    assert pattern_of("acloud_storage_upload", "cloud_storage_upload") == twin
    assert pattern_of("AsyncConnector.fetch_one", "Connector.fetch_one") == twin
    assert pattern_of("return_value_to_state_sync", "return_value_to_state") == twin
    assert pattern_of("async_sso_client_config", "sso_client_config") == twin
    assert pattern_of("Block._save_sync", "Block._save") == twin
    assert pattern_of("_create_task_run_locally", "Task.create_local_run") == ""
    assert pattern_of("delete_vantage_settings", "delete_cloudzero_settings") == ""
    assert pattern_of("alist", "acancel") == ""


def test_deliberate_rules_mark_pairs():
    from vernacular.audit.render import deliberate_reason
    m = {"q": "parse_info", "other_q": "parse_info", "path": "datasets/eu/scripts/parse_a.py",
         "other_path": "datasets/eu/scripts/parse_b.py"}
    assert deliberate_reason(m) == ""
    assert "scripts/parse_" in deliberate_reason(m, [r"scripts/parse_"])
    assert deliberate_reason(m, [r"^connectors/"]) == ""
