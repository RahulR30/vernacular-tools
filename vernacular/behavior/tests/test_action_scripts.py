import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
EXAMPLES = ROOT / "examples" / "behavior"
MARKER = "<!-- vernacular-behavior-diff -->"
CONFIG = "function: pricing:compute_total\nsynthetic: orders\ncount: 300\nexpect: {CA: +0.50}\n"
# Stands in for `gh api`: keeps one comment per first line in $FAKE; every write is logged.
FAKE_GH = '''#!/usr/bin/env bash
[ -n "${FAKE_FAIL:-}" ] && { echo "HTTP 403" >&2; exit 1; }
slot="$FAKE/comment$(printf '%s' "$MARKER" | cksum | cut -d' ' -f1)"
case "$*" in
  *"-X POST"*|*"-X PATCH"*)
    echo "$3 $4" >> "$FAKE/writes"
    for a in "$@"; do case "$a" in body=@*) cp "${a#body=@}" "$slot";; esac; done;;
  *) [ -f "$slot" ] && echo 77 || true;;
esac
'''


@unittest.skipUnless(shutil.which("bash") and shutil.which("git"), "needs bash and git")
class ActionScriptsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo, self.fake = self.tmp / "repo", self.tmp / "fake"
        for d in (self.repo, self.fake, self.tmp / "temp"):
            d.mkdir()
        gh = self.fake / "gh"
        gh.write_text(FAKE_GH)
        gh.chmod(0o755)
        self.git("init", "-q", "-b", "main")
        self.write("vernacular.yml", CONFIG)
        self.base = self.commit(EXAMPLES / "pricing_base.py")

    def git(self, *args):
        return subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.com",
             "-c", "commit.gpgsign=false", *args],
            cwd=self.repo, check=True, capture_output=True, text=True).stdout.strip()

    def write(self, name, text):
        (self.repo / name).write_text(text)

    def commit(self, pricing=None):
        if pricing:
            shutil.copy(pricing, self.repo / "pricing.py")
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", "x")
        return self.git("rev-parse", "HEAD")

    def action(self, base, head, **env):
        self.output, self.summary = self.tmp / "output", self.tmp / "summary"
        self.output.write_text("")
        self.summary.write_text("")
        run, post = (str(ROOT / "scripts" / name) for name in ("run.sh", "post-comment.sh"))
        r = subprocess.run(   # the two steps of action.yml
            ["bash", "-c", 'bash "$0"; code=$?; GH_TOKEN=secret bash "$1"; exit $code', run, post],
            cwd=self.repo, capture_output=True, text=True,
            env={**os.environ, "PATH": f"{self.fake}:{os.environ['PATH']}", "FAKE": str(self.fake),
                 "CONFIG": "vernacular.yml", "FAIL_ON_FLAGGED": "true", "PR_NUMBER": "1",
                 "BASE_SHA": base, "HEAD_SHA": head, "GITHUB_REPOSITORY": "o/r",
                 "GITHUB_WORKSPACE": str(self.repo), "GITHUB_ACTION_PATH": str(ROOT),
                 "RUNNER_TEMP": str(self.tmp / "temp"), "GITHUB_OUTPUT": str(self.output),
                 "GITHUB_STEP_SUMMARY": str(self.summary), **env})
        self.assertNotIn("Traceback", self.comment)
        return r

    @property
    def comments(self):
        return [p.read_text() for p in sorted(self.fake.glob("comment*"))]

    @property
    def comment(self):
        return next(iter(self.comments), "")

    @property
    def writes(self):
        return (self.fake / "writes").read_text().splitlines()

    def test_flagged_then_fixed_updates_one_comment(self):
        r = self.action(self.base, self.commit(EXAMPLES / "pricing_head.py"))
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertTrue(self.comment.startswith(MARKER))
        self.assertIn("need a human decision", self.comment)
        r = self.action(self.base, self.commit(EXAMPLES / "pricing_head_fixed.py"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("· 0 flagged", self.comment)
        self.assertEqual(self.output.read_text(), "flagged=0\n")
        self.assertEqual(self.writes, ["POST repos/o/r/issues/1/comments",
                                       "PATCH repos/o/r/issues/comments/77"])

    @unittest.skipUnless(shutil.which("jq"), "needs jq")
    def test_only_its_own_comment_is_updated(self):
        (self.fake / "gh").write_text(
            '#!/usr/bin/env bash\ncase "$*" in *"-X "*) echo "$3 $4" >> "$FAKE/writes";;\n'
            '*) while [ "$1" != --jq ]; do shift; done; jq -r "$2" "$FAKE/list";; esac\n')
        others = [{"id": 1, "body": "Looks good"}, {"id": 2, "body": f"Quoting {MARKER}"},
                  {"id": 3, "body": "<!-- vernacular-behavior-diff: checks/fees.yml -->\nx"}]
        for extra, expected in (([], "POST repos/o/r/issues/1/comments"),
                                ([{"id": 4, "body": f"{MARKER}\nold"}],
                                 "PATCH repos/o/r/issues/comments/4")):
            (self.fake / "list").write_text(json.dumps(others + extra))
            self.action(self.base, self.base)
            self.assertEqual((self.fake / "writes").read_text().splitlines()[-1], expected)

    def test_flagged_can_be_advisory(self):
        r = self.action(self.base, self.commit(EXAMPLES / "pricing_head.py"), FAIL_ON_FLAGGED="false")
        self.assertEqual(r.returncode, 0)
        self.assertNotIn("flagged=0", self.output.read_text())

    def test_only_false_makes_it_advisory(self):
        head = self.commit(EXAMPLES / "pricing_head.py")
        for value, code in (("False", 0), ("True", 1), ("yes", 1), ("", 1)):
            with self.subTest(value):
                self.assertEqual(self.action(self.base, head, FAIL_ON_FLAGGED=value).returncode, code)

    def test_several_configs_get_their_own_comment(self):
        self.write("second.yml", CONFIG)
        self.write("broken.yml", "nope\n")
        head = self.commit(EXAMPLES / "pricing_head.py")
        r = self.action(self.base, head, CONFIG="vernacular.yml\n  second.yml\n")
        self.assertEqual((r.returncode, len(self.comments)), (1, 2))
        rows = int(self.output.read_text().removeprefix("flagged="))
        self.assertEqual(sum(f"{rows // 2} flagged" in c for c in self.comments), 2)
        r = self.action(self.base, head, CONFIG="broken.yml\nvernacular.yml")
        self.assertEqual((r.returncode, len(self.comments)), (2, 3))
        self.assertEqual(self.action(self.base, head, CONFIG="\n").returncode, 2)

    def test_code_under_test_gets_no_token(self):
        leak = "import os\ndef compute_total(order):\n    return os.environ.get('GH_TOKEN'){}\n"
        self.write("pricing.py", leak.format(""))
        base = self.commit()
        self.write("pricing.py", leak.format(" or 'none'"))
        self.action(base, self.commit(), GH_TOKEN="secret")
        self.assertIn("none", self.comment)
        self.assertNotIn("secret", self.comment)

    def test_error_replaces_an_earlier_clean_comment(self):
        self.action(self.base, self.commit())
        self.assertIn("0 flagged", self.comment)
        self.write("vernacular.yml", CONFIG.replace("compute_total", "nope"))
        r = self.action(self.base, self.commit())
        self.assertEqual(r.returncode, 2)
        self.assertIn("Not checked", self.comment)
        self.assertIn("no attribute 'nope'", self.comment)
        self.assertNotIn("0 flagged", self.comment)
        self.assertNotIn("Traceback", r.stdout + r.stderr)
        self.assertEqual(self.output.read_text(), "")

    def test_ignores_changes_made_on_the_base_branch_since_the_pr_started(self):
        self.git("checkout", "-q", "-b", "feature")
        self.write("notes.txt", "x")
        head = self.commit()
        self.git("checkout", "-q", "main")
        base = self.commit(EXAMPLES / "pricing_head.py")
        r = self.action(base, head)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("· 0 changed", self.comment)

    def test_target_repo_cannot_shadow_the_tool(self):
        (self.repo / "vernacular").mkdir()
        self.write("vernacular/__init__.py", "")
        self.write("argparse.py", "raise RuntimeError('repo file imported')\n")
        r = self.action(self.base, self.commit())
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_failed_comment_warns_and_keeps_the_verdict(self):
        r = self.action(self.base, self.commit(EXAMPLES / "pricing_head.py"), FAKE_FAIL="1")
        self.assertEqual(r.returncode, 1)
        self.assertIn("::warning::Could not post", r.stdout)
        self.assertIn("need a human decision", self.summary.read_text())

    def test_shallow_or_missing_commits_exit_2(self):
        self.assertEqual(self.action("0" * 40, self.base).returncode, 2)
        self.assertIn("fetch-depth: 0", self.comment)
        self.assertEqual(self.action("", "").returncode, 2)

    def test_long_report_is_cut(self):
        report = self.tmp / "temp" / "vernacular" / "1.md"
        report.parent.mkdir()
        report.write_text(MARKER + "\n" + "é row\n" * 20000, encoding="utf-8")
        subprocess.run(["bash", str(ROOT / "scripts" / "post-comment.sh")], check=True,
                       env={**os.environ, "PATH": f"{self.fake}:{os.environ['PATH']}",
                            "FAKE": str(self.fake), "RUNNER_TEMP": str(self.tmp / "temp"),
                            "GITHUB_REPOSITORY": "o/r", "PR_NUMBER": "1"})
        self.assertLess(len(self.comment), 65536)
        self.assertTrue(self.comment.startswith(MARKER))
        self.assertIn("Cut to fit", self.comment)


if __name__ == "__main__":
    unittest.main()
