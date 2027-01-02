"""Behavior diff tests. Run: python -m unittest discover -s vernacular/behavior/tests"""
import json
import subprocess
import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from vernacular.behavior import Side, behavior_diff, synthetic_orders
from vernacular.behavior.__main__ import main as cli_main
from vernacular.behavior.core import as_decimal, compare
from vernacular.behavior.corpus import CorpusItem, load_corpus
from vernacular.behavior.expect import Expected
from vernacular.behavior.report import render_json, render_markdown

EXAMPLES = Path(__file__).resolve().parents[3] / "examples" / "behavior"
BASE = Side("base", file=str(EXAMPLES / "pricing_base.py"))
HEAD = Side("head", file=str(EXAMPLES / "pricing_head.py"))          # planted OR bug
FIXED = Side("head", file=str(EXAMPLES / "pricing_head_fixed.py"))   # intended only


def diff(head, count=1000, **kw):
    return behavior_diff(BASE, head, "pricing", "compute_total",
                         synthetic_orders(count, seed=0), **kw)


class TestReplay(unittest.TestCase):
    def test_unchanged_function_zero_changed(self):
        d = diff(Side("head", file=str(EXAMPLES / "pricing_base.py")))
        self.assertEqual(len(d.changed), 0)
        self.assertEqual(len(d.flagged), 0)
        self.assertEqual(d.stats()["pct_changed"], 0.0)

    def test_intended_fee_change_only_target_jurisdiction(self):
        d = diff(FIXED, expect={"CA": Expected(Decimal("0.50"))})
        groups = d.stats()["groups"]
        self.assertGreater(groups["CA"]["changed"], 0)
        for name, g in groups.items():
            if name != "CA":
                self.assertEqual(g["changed"], 0, name)
        self.assertEqual(len(d.flagged), 0)
        # Every changed CA order moves by exactly the $0.50 fee increase.
        self.assertTrue(all(r.delta == Decimal("0.5") for r in d.changed))

    def test_planted_jurisdiction_bug_flagged(self):
        d = diff(HEAD, expect={"CA": Expected(Decimal("0.50"))})
        self.assertGreater(len(d.flagged), 0)
        self.assertTrue(all(r.group == "OR" for r in d.flagged))
        self.assertTrue(all(r.delta == Decimal("3.0") for r in d.flagged))
        self.assertIn("outside expected group", d.flagged[0].flags[0])

    def test_error_change_flagged(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "m_base.py"
            head = Path(td) / "m_head.py"
            base.write_text("def f(x):\n    return x / 2\n")
            head.write_text("def f(x):\n    if x == 0:\n        raise ValueError('zero')\n    return x / 2\n")
            items = [CorpusItem([0], {}, "g", "zero"), CorpusItem([4], {}, "g")]
            d = behavior_diff(Side("base", file=str(base)), Side("head", file=str(head)),
                              "m", "f", items)
        self.assertEqual(d.stats()["error_changes"], 1)
        self.assertEqual(len(d.flagged), 1)
        self.assertEqual(d.flagged[0].status, "error-change")


class TestNumeric(unittest.TestCase):
    def test_delta_math_to_the_cent(self):
        self.assertEqual(as_decimal(10.10), Decimal("10.1"))
        self.assertEqual(as_decimal(Decimal("2.50")), Decimal("2.50"))
        self.assertIsNone(as_decimal(True))
        self.assertIsNone(as_decimal("3.00"))
        self.assertEqual(compare(100.00, 100.01)[0].delta, Decimal("0.01"))
        self.assertEqual(compare(100.00, 100.00), [])
        near = compare(*({"__type__": "Decimal", "value": v} for v in ("1.005", "1.01")),
                       tolerance=Decimal("0.01"))
        self.assertEqual([c.kind for c in near], ["tolerated"])

    def test_sign_flip_and_large_delta_flagged(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "m_base.py"
            head = Path(td) / "m_head.py"
            base.write_text("def f(x):\n    return x\n")
            head.write_text("def f(x):\n    return -x - 10\n")
            d = behavior_diff(Side("base", file=str(base)), Side("head", file=str(head)),
                              "m", "f", [CorpusItem([1], {}, "g")])
        flags = " ".join(d.flagged[0].flags)
        self.assertIn("sign flip", flags)
        self.assertIn("large delta", flags)


class TestCorpusAndReport(unittest.TestCase):
    def test_synthetic_orders_deterministic_with_edges(self):
        a, b = synthetic_orders(500, seed=3), synthetic_orders(500, seed=3)
        self.assertEqual([i.args for i in a], [i.args for i in b])
        labels = {i.label for i in a}
        self.assertIn("zero subtotal", labels)
        self.assertIn("exempt customer", labels)
        self.assertTrue(all(i.group for i in a))

    def test_load_corpus(self):
        items = load_corpus(EXAMPLES / "corpus.json")
        self.assertEqual(len(items), 200)
        self.assertTrue(all(i.group for i in items))

    def test_report_shape(self):
        d = diff(HEAD, count=500, expect_groups=["CA"])
        md = render_markdown(d)
        for needle in ("behavior diff", "replayed", "verified unchanged",
                       "Flagged", "| OR |", "<details>"):
            self.assertIn(needle, md)
        payload = json.loads(render_json(d))
        self.assertEqual(payload["replayed"], 500)
        self.assertGreater(payload["flagged"], 0)
        self.assertTrue(payload["flagged_rows"][0]["flags"])


class TestGitRefsAndCli(unittest.TestCase):
    def _repo(self, td):
        repo = Path(td) / "repo"
        repo.mkdir()
        def git(*args):
            subprocess.run(["git", "-C", str(repo), *args], check=True,
                           capture_output=True, text=True)
        git("init", "-q")
        git("config", "user.email", "t@example.com")
        git("config", "user.name", "Test")
        (repo / "pricing.py").write_text(
            (EXAMPLES / "pricing_base.py").read_text())
        git("add", "."); git("commit", "-qm", "base")
        git("branch", "base")
        (repo / "pricing.py").write_text(
            (EXAMPLES / "pricing_head.py").read_text())
        git("commit", "-qam", "head with bug")
        return repo

    def test_git_refs(self):
        with tempfile.TemporaryDirectory() as td:
            repo = self._repo(td)
            d = behavior_diff(Side("base", repo=str(repo), ref="base"),
                              Side("head", repo=str(repo), ref="HEAD"),
                              "pricing", "compute_total",
                              synthetic_orders(500, seed=0),
                              expect_groups=["CA"])
            self.assertGreater(len(d.flagged), 0)
            # Worktrees cleaned up.
            out = subprocess.run(["git", "-C", str(repo), "worktree", "list"],
                                 capture_output=True, text=True).stdout
            self.assertEqual(len(out.strip().splitlines()), 1)

    def test_cli_exit_codes(self):
        common = ["diff", "--function", "pricing:compute_total",
                  "--synthetic", "orders", "--count", "500",
                  "--expect", "CA=+0.50", "--out"]
        with tempfile.TemporaryDirectory() as td:
            out = str(Path(td) / "r.md")
            clean = cli_main(common + [out, "--base-file",
                                       str(EXAMPLES / "pricing_base.py"),
                                       "--head-file",
                                       str(EXAMPLES / "pricing_head_fixed.py")])
            buggy = cli_main(common + [out, "--base-file",
                                       str(EXAMPLES / "pricing_base.py"),
                                       "--head-file",
                                       str(EXAMPLES / "pricing_head.py")])
        self.assertEqual(clean, 0)
        self.assertEqual(buggy, 1)

    def test_cli_errors_exit_2_not_1(self):
        # Missing files/corpus are usage errors (2), never "flagged" (1),
        # and must not raise a traceback.
        base = ["diff", "--function", "pricing:compute_total",
                "--base-file", str(EXAMPLES / "pricing_base.py"),
                "--head-file", str(EXAMPLES / "pricing_head.py")]
        self.assertEqual(cli_main(base + ["--corpus", "/nope.json"]), 2)
        missing = ["diff", "--function", "pricing:compute_total",
                   "--base-file", "/nope.py",
                   "--head-file", str(EXAMPLES / "pricing_head.py"),
                   "--synthetic", "orders", "--count", "10"]
        self.assertEqual(cli_main(missing), 2)
        with self.assertRaises(SystemExit) as cm:
            cli_main(base + ["--synthetic", "orders", "--count", "-5"])
        self.assertEqual(cm.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
