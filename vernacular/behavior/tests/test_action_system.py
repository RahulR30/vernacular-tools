import inspect
import json
import re
import tempfile
import textwrap
import unittest
from decimal import Decimal
from pathlib import Path

from vernacular.behavior import behavior_diff
from vernacular.behavior.__main__ import DIFF_OPTIONS, main
from vernacular.behavior.config import OPTIONS, ConfigError, parse_config
from vernacular.behavior.expect import Expected
from vernacular.behavior.weekly import render_weekly, summarize


class ConfigTest(unittest.TestCase):
    def test_inline(self):
        cfg = parse_config(
            "function: billing.tax:compute_total\nsynthetic: orders\n"
            "count: 500\nexpect-groups: [CA, OR]\nflag-delta: 2.5\n")
        self.assertEqual((cfg.function, cfg.count), ("billing.tax:compute_total", 500))
        self.assertEqual(cfg.options, {"expect_groups": ["CA", "OR"], "flag_delta": Decimal("2.5")})

    def test_block_list_and_corpus(self):
        cfg = parse_config(
            "function: a:b\ncorpus: fixtures/orders.json\n"
            "expect-groups:\n  - CA\n  - OR\n", base_dir=Path("/repo"))
        self.assertEqual(cfg.options["expect_groups"], ["CA", "OR"])
        self.assertEqual(cfg.corpus_path(), Path("/repo/fixtures/orders.json"))

    def test_errors(self):
        for text in ["synthetic: orders\n",
                     "function: nope\nsynthetic: orders\n",
                     "function: a:b\n",
                     "function: a:b\ncorpus: x.json\nsynthetic: orders\n",
                     "function: a:b\nsynthetic: widgets\n",
                     "function: a:b\nsynthetic: orders\nbogus: 1\n",
                     "function: a:b\nsynthetic: orders\ncount: -1\n",
                     "function: a:b\nsynthetic: orders\ntolerance: inf\n",
                     "function: a:b\nsynthetic: orders\nflag-delta: nan\n",
                     "function a:b\n",
                     "function: a:b\ncorpus: [x.json]\n",
                     "function: a:b\nsynthetic: orders\nexpect: [CA]\n",
                     "function: a:b\nsynthetic: orders\nexpect: {CA: lots}\n",
                     "function: a:b\nsynthetic: orders\nexpect: {CA: 0}\n",
                     "function: a:b\nsynthetic: orders\nexpect-groups: [CA\n",
                     "function: a:b\nsynthetic: orders\npath: 'src\n",
                     "function: a:b\nfunction: a:b\nsynthetic: orders\n",
                     "function: a:b\nsynthetic: orders\n  stray\n"]:
            with self.assertRaises(ConfigError, msg=text):
                parse_config(text)

    def test_comments_quotes_and_document_start(self):
        cfg = parse_config(
            "---\n# top\nfunction: a:b  # the function\ncorpus: 'a #1.json' # file\n"
            'expect-groups: ["CA, USA", OR]   # two groups\n'
            "expect:  # amounts\n  CA: +0.50  # cents\n  'N Y': +1%\n"
            "path: src\nreplays: 2\nper-call-timeout: 5\n")
        self.assertEqual(cfg.corpus, "a #1.json")
        self.assertEqual(cfg.options, {
            "expect_groups": ["CA, USA", "OR"], "path": ["src"], "replays": 2, "per_call_timeout": 5.0,
            "expect": {"CA": Expected(Decimal("0.50")), "N Y": Expected(Decimal(1), True)}})

    def test_documented_configs_are_valid(self):
        root = Path(__file__).resolve().parents[3]
        parse_config((root / "examples/behavior/vernacular.yml").read_text())
        text = (root / "docs/design-partners.md").read_text()
        blocks = [textwrap.dedent(b) for b in re.findall(r"^ *```yaml\n(.*?)^ *```", text, re.S | re.M)]
        configs = [b for b in blocks if b.startswith("function:")]
        self.assertTrue(configs)
        for block in configs:
            parse_config(block)

    def test_every_option_is_a_parameter_of_the_diff(self):
        names = {key.replace("-", "_") for key in OPTIONS}
        self.assertLessEqual(names, inspect.signature(behavior_diff).parameters.keys())
        self.assertEqual(names - {"expect"}, set(DIFF_OPTIONS))


class WeeklyTest(unittest.TestCase):
    def runs(self):
        return [
            {"replayed": 10000, "changed": 1275, "flagged": 661,
             "feedback": {"intended": 10, "bug": 2, "noise": 1}},
            {"replayed": 10000, "changed": 614, "flagged": 0,
             "flagged_rows": [{"feedback": "noise"}]},
        ]

    def test_summarize(self):
        s = summarize(self.runs())
        self.assertEqual(s["runs"], 2)
        self.assertEqual(s["clean_runs"], 1)
        self.assertEqual(s["feedback"], {"intended": 10, "bug": 2, "noise": 2})
        self.assertAlmostEqual(s["false_alarm_rate"], 2 / 14, places=3)

    def test_render_and_cli(self):
        text = render_weekly(self.runs())
        self.assertIn("Defects caught pre-merge (bug): 2", text)
        self.assertIn("validation met", text)
        with tempfile.TemporaryDirectory() as d:
            paths = []
            for i, run in enumerate(self.runs()):
                p = Path(d) / f"run{i}.json"
                p.write_text(json.dumps(run))
                paths.append(str(p))
            out = Path(d) / "weekly.md"
            self.assertEqual(main(["weekly", *paths, "--out", str(out)]), 0)
            self.assertIn("PRs checked: 2", out.read_text())

    def test_cli_bad_config_exit_2(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = Path(d) / "vernacular.yml"
            cfg.write_text("bogus: 1\n")
            code = main(["run", "--config", str(cfg), "--repo", d,
                         "--base", "a", "--head", "b"])
            self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
