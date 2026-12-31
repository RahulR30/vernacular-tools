import subprocess
import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from vernacular.behavior import CorpusItem, Side, behavior_diff
from vernacular.behavior.config import parse_config

ITEMS = [CorpusItem(args=[n], group="CA") for n in (10, 20)]


class FlagDefaultTest(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.dir = Path(td.name)
        (self.dir / "base.py").write_text(
            "from decimal import Decimal\ndef f(x):\n    return Decimal(x)\n")
        (self.dir / "head.py").write_text(
            "from decimal import Decimal\ndef f(x):\n    return Decimal(x) + Decimal('0.01')\n")

    def flagged(self, **kw):
        d = behavior_diff(Side("base", file=str(self.dir / "base.py")),
                          Side("head", file=str(self.dir / "head.py")), "m", "f", ITEMS, **kw)
        self.assertEqual(d.rows[0].delta, Decimal("0.01"))
        return d.flagged

    def test_one_cent_is_flagged_without_groups(self):
        for groups in (None, []):
            rows = self.flagged(expect_groups=groups)
            self.assertEqual(len(rows), 2)
            self.assertIn("numeric change", rows[0].flags[0])

    def test_small_change_in_expected_group_is_not_flagged(self):
        self.assertEqual(self.flagged(expect_groups=["CA"]), [])

    def test_explicit_threshold_is_honoured(self):
        self.assertEqual(self.flagged(flag_delta=Decimal("5")), [])
        self.assertEqual(len(self.flagged(flag_delta=Decimal("0"), expect_groups=["CA"])), 2)

    def test_config_leaves_the_default_to_the_diff(self):
        cfg = parse_config("function: a:b\nsynthetic: orders\n")
        self.assertIsNone(cfg.flag_delta)

    def test_cli_exits_1_on_one_cent(self):
        (self.dir / "c.json").write_text('[{"args": [10]}]')
        cmd = [sys.executable, "-m", "vernacular.behavior", "diff",
               "--base-file", str(self.dir / "base.py"), "--head-file", str(self.dir / "head.py"),
               "--function", "m:f", "--corpus", str(self.dir / "c.json")]
        root = Path(__file__).resolve().parents[3]
        self.assertEqual(subprocess.run(cmd, cwd=root, capture_output=True).returncode, 1)
        self.assertEqual(subprocess.run([*cmd, "--flag-delta", "5"], cwd=root,
                                        capture_output=True).returncode, 0)


if __name__ == "__main__":
    unittest.main()
