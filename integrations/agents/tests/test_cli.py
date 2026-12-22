"""The `vernacular` CLI: init, map, check, snapshot."""
import json
import sys

from conftest import DUPLICATE, FIXED, NEW_CODE, cli, init, make_repo


def test_init_writes_config_and_excludes_state(repo):
    p = init(repo)
    assert "indexed" in p.stdout and "1 functions" in p.stdout
    cfg = json.loads((repo / ".vernacular" / "config.json").read_text())
    assert cfg["source_root"] == "." and cfg["probe_python"] == sys.executable
    assert cfg["gate"]["max_rejections"] == 2 and cfg["agents"] == ["claude-code"]
    assert "/.vernacular/" in (repo / ".git" / "info" / "exclude").read_text()
    from conftest import git
    assert ".vernacular" not in git(repo, "status", "--porcelain").stdout


def test_map_prints_ranked_entries(repo):
    init(repo)
    p = cli(repo, "map", "report the mean of a list of numbers", check=True)
    assert "## Map of existing code" in p.stdout and "pkg.stats.mean_of(xs)" in p.stdout
    p = cli(repo, "map", "--search", "--json", "arithmetic mean", check=True)
    rows = json.loads(p.stdout)
    assert rows[0]["qname"] == "pkg.stats.mean_of" and rows[0]["location"] == "pkg/stats.py:2"


def test_check_against_head_and_session(repo):
    init(repo)
    (repo / "pkg" / "report.py").write_text(DUPLICATE)
    p = cli(repo, "check", "--against", "head")
    assert p.returncode == 1 and "`average` duplicates `pkg.stats.mean_of`" in p.stdout
    p = cli(repo, "check", "--json")
    res = json.loads(p.stdout)
    assert res["baseline"] == "session"
    (d,) = res["duplicates"]
    assert d["new"] == "pkg.report.average" and d["existing_location"] == "pkg/stats.py:2" and d["blocking"]
    assert cli(repo, "check", "pkg/stats.py", "--json").returncode == 0   # path filter
    (repo / "pkg" / "report.py").write_text(FIXED)
    p = cli(repo, "check")
    assert p.returncode == 0 and "no blocking duplicates" in p.stdout


def test_check_keep_note_counts_as_justified(repo):
    init(repo)
    (repo / "pkg" / "report.py").write_text(DUPLICATE.replace(
        "def average", "# vernacular: keep accumulates in float to avoid integer overflow on numpy ints\ndef average"))
    res = json.loads(cli(repo, "check", "--json").stdout)
    assert res["duplicates"][0]["justified"] and not res["duplicates"][0]["blocking"]


def test_snapshot_moves_the_baseline(repo):
    init(repo)
    (repo / "pkg" / "scale.py").write_text(NEW_CODE)
    cli(repo, "snapshot", check=True)
    (repo / "pkg" / "report.py").write_text(DUPLICATE)
    assert cli(repo, "check").returncode == 1
    cli(repo, "snapshot", check=True)    # the duplicate is now part of the baseline
    assert cli(repo, "check").returncode == 0


def test_src_layout(tmp_path):
    repo = make_repo(tmp_path, layout="src")
    init(repo)
    assert json.loads((repo / ".vernacular" / "config.json").read_text())["source_root"] == "src"
    assert "pkg.stats.mean_of" in cli(repo, "map", "mean of a list of numbers", check=True).stdout
    (repo / "src" / "pkg" / "report.py").write_text(DUPLICATE)
    res = json.loads(cli(repo, "check", "--against", "head", "--json").stdout)
    assert [d["existing_location"] for d in res["duplicates"]] == ["src/pkg/stats.py:2"]


def test_python_m_integrations_agents():
    import subprocess
    from conftest import AGENTS_DIR
    p = subprocess.run([sys.executable, "-m", "integrations.agents", "--version"], cwd=AGENTS_DIR.parents[1],
                       capture_output=True, text=True)
    assert p.returncode == 0 and "vernacular" in p.stdout
