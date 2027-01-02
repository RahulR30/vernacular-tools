"""Runs that must not pass quietly: unexecuted code, changed classes, erroring inputs, bad input."""
import contextlib
import io
import json
import os
import subprocess
import tempfile
import time
import unittest
from decimal import Decimal
from pathlib import Path
from unittest import mock

from vernacular.behavior import CorpusItem, render_json, render_markdown
from vernacular.behavior.__main__ import main
from vernacular.behavior.corpus import load_corpus
from vernacular.behavior.expect import Expected, parse_expected
from vernacular.behavior.tests.test_hardening import git_diff, git_repo, replay, returns

INVOICE = ("{rate}class Invoice:\n    def __init__(self, x):\n        self.subtotal = x\n"
           "    @property\n    def total(self):\n        return self.subtotal * {expr}\n"
           "def f(x):\n    return Invoice(x)\n")
DISCOUNT = ("def f(order):\n    if order == 'wholesale':\n        return {}\n    return 10\n")


class TestUnexecutedChanges(unittest.TestCase):
    def assertNotProven(self, diff, text):
        self.assertTrue(diff.needs_review)
        self.assertIn(text, " ".join(diff.flags))
        self.assertNotIn("No behavior change", render_markdown(diff))

    def test_changed_branch_no_input_reaches(self):
        base, head = DISCOUNT.format(5), DISCOUNT.format(-9999)
        self.assertNotProven(replay(base, head, ["retail"]), "1 changed statement in `f` never ran")
        d = replay(base, head, ["retail", "wholesale"])
        self.assertEqual(d.flags, [])
        self.assertEqual(len(d.flagged), 1)

    def test_removed_branch_no_input_reached(self):
        d = replay(DISCOUNT.format(5), "def f(order):\n    return 10\n", ["retail"])
        self.assertNotProven(d, "1 removed statement in `f` never ran")

    def test_body_on_its_conditions_line_is_not_assumed_to_run(self):
        for header in ("if x == 99: ", "if (x ==\n            99): "):
            head = f"def f(x):\n    {header}return -9999\n    return 10\n"
            self.assertNotProven(replay(returns("10"), head), "in `f` may not have run")
        loop = "def f(x):\n    for i in []: x = -9999\n    return 10\n"
        self.assertNotProven(replay(returns("10"), loop), "in `f` may not have run")

    def test_one_line_helper_nobody_calls(self):
        code = "def helper(): return {}\ndef f(x):\n    if x == 99:\n        return helper()\n    return 1\n"
        self.assertNotProven(replay(code.format(1), code.format(2)), "in `helper` never ran")
        code = "def helper(): return {}\ndef f(x):\n    return helper() * 0\n"
        self.assertEqual(replay(code.format(1), code.format(2)).flags, [])

    def test_branch_before_a_timeout_still_counts(self):
        slow = ("import time\ndef f(x):\n    if x == 0:\n        time.sleep(5)\n"
                "    y = x + {}\n    return y\n")
        d = replay(slow.format(1), slow.format(1.0), [0, 1], per_call_timeout=0.2, replays=2)
        self.assertEqual(d.flags, [])

    def test_formatting_comments_and_docstrings_do_not_count(self):
        tidy = ('def f(order):\n    """New docs."""\n    # why\n    if (order ==\n            "wholesale"):\n'
                "        return (5)\n\n    return 10\n")
        d = replay(DISCOUNT.format(5), tidy, ["retail"])
        self.assertEqual((d.flags, d.notes, d.flagged), ([], [], []))

    def test_unrelated_function_is_a_note_and_a_helper_is_a_flag(self):
        code = ("def helper():\n    return {0}\ndef other():\n    return {0}\n"
                "def f(x):\n    if x == 99:\n        return helper()\n    return 1\n")
        d = replay(code.format(1), code.format(2))
        self.assertNotProven(d, "`helper` never ran")
        self.assertNotIn("other", " ".join(d.flags))
        self.assertIn("`other` never ran", " ".join(d.notes))

    def test_helper_reached_through_a_table_or_another_file(self):
        with tempfile.TemporaryDirectory() as td:
            fees = "class Fees:\n    def late(self):\n        return {}\n"
            main_file = ("from fees import Fees\nRULES = {'late': Fees().late}\n"
                         "def f(x):\n    return RULES['late']() if x == 99 else 1\n")
            repo = git_repo(td, {"m.py": main_file, "fees.py": fees.format(1), "apart.py": "A = 1\n"},
                            {"fees.py": fees.format(2), "apart.py": "A = 2\n"})
            d = git_diff(repo)
        self.assertNotProven(d, "in `Fees.late` never ran, from fees.py:3")
        self.assertIn("1 changed file not loaded by this function, so not checked: apart.py", d.notes)

    def test_type_checking_imports_are_ignored(self):
        code = ("from __future__ import annotations\nfrom typing import TYPE_CHECKING\n"
                "if TYPE_CHECKING:\n    from {} import Order\ndef f(x: Order):\n    return 1\n")
        self.assertFalse(replay(code.format("a"), code.format("b")).needs_review)

    def test_every_result_none(self):
        body = "def f(o):\n    try:\n        return o['due'] * {}\n    except KeyError:\n        return None\n"
        d = replay(body.format(2), body.format(-2), [{"amount": 1}, {"amount": 2}])
        self.assertNotProven(d, "Every input returns None")


class TestReturnedObjects(unittest.TestCase):
    def test_changed_property_is_inconclusive(self):
        d = replay(INVOICE.format(rate="", expr="1.05"), INVOICE.format(rate="", expr="9.99"))
        self.assertEqual(d.rows[0].status, "inconclusive")
        self.assertIn("code of a returned class changed: m.Invoice", d.rows[0].flags)

    def test_changed_constant_a_method_uses(self):
        code = [INVOICE.format(rate=f"RATE = {r}\n", expr="RATE") for r in (1.05, 9.99)]
        self.assertEqual(replay(*code).rows[0].status, "inconclusive")

    def test_changed_base_class_or_nested_object(self):
        code = ("class Base:\n    def total(self): return {}\nclass Inv(Base):\n    pass\n"
                "def f(x):\n    return [{{'inv': Inv()}}]\n")
        self.assertEqual(replay(code.format(1), code.format(2)).rows[0].status, "inconclusive")

    def test_constructor_and_unrelated_changes_stay_clean(self):
        base = INVOICE.format(rate="", expr="1.05")
        head = base.replace("self.subtotal = x", "self.subtotal = x + 0").replace(
            "return Invoice(x)", "inv = Invoice(x)\n    return inv")
        d = replay(base, head)
        self.assertEqual((d.rows[0].status, d.needs_review), ("unchanged", False))

    def test_new_enum_member_stays_clean(self):
        code = "import enum\nclass Plan(enum.Enum):\n    A = 1\n{}def f(x):\n    return Plan.A\n"
        self.assertFalse(replay(code.format(""), code.format("    B = 2\n")).needs_review)


class TestErroringInputs(unittest.TestCase):
    BODY = "def f(x):\n    if x > 0:\n        raise KeyError('k')\n    return 1\n"

    def test_mostly_errors_is_not_verified(self):
        d = replay(self.BODY, self.BODY, range(100))
        self.assertIn("99 of 100 inputs raise the same error", " ".join(d.flags))
        self.assertIn("· 1 verified unchanged · 99 same error ·", render_markdown(d))
        self.assertTrue(json.loads(render_json(d))["needs_review"])

    def test_a_few_errors_pass(self):
        self.assertFalse(replay(self.BODY, self.BODY, [0] * 9 + [1]).needs_review)


class TestExpectedChange(unittest.TestCase):
    def rows(self, head, base="100.0 + x * 0", change="+0.50", inputs=(1,), **kw):
        return replay(returns(base), returns(head), inputs, expect={"g": parse_expected(change)}, **kw)

    def test_only_the_stated_amount_passes(self):
        for head, flagged in (("100.5", False), ("100.51", True), ("95.01", True), ("100.0", False),
                              ("'100.5'", True)):
            with self.subTest(head):
                self.assertEqual(self.rows(head, base="100.0").needs_review, flagged)
        self.assertIn("-4.99, expected +0.50", self.rows("95.01", base="100.0").rows[0].flags[0])
        self.assertTrue(self.rows("100.51", base="100.0", flag_delta=Decimal("5")).needs_review)

    def test_percent_allows_a_cent_of_rounding(self):
        up = self.rows("round(x * 1.01, 2)", base="x", change="1%", inputs=[10.55, 5000.0, 99.99])
        self.assertFalse(up.needs_review)
        self.assertTrue(self.rows("x * 1.02", base="x", change="1%", inputs=[100.0]).needs_review)

    def test_nested_amounts_must_each_match(self):
        base = "{'fee': 2.5, 'total': 10.0}"
        self.assertFalse(self.rows("{'fee': 3.0, 'total': 10.5}", base=base).needs_review)
        self.assertTrue(self.rows("{'fee': 3.0, 'total': 11.0}", base=base).needs_review)

    def test_mistyped_group_and_missing_change_are_reported(self):
        d = replay(returns("1"), returns("2"), expect={"typo": Expected(Decimal(1))})
        self.assertIn("Expected group not in the corpus: typo", d.flags)
        self.assertIn("nothing changed there", " ".join(self.rows("100.0", base="100.0").notes))


class TestIsolation(unittest.TestCase):
    def test_environment_is_a_short_list(self):
        body = returns("sorted(os.environ)", "import os")
        with mock.patch.dict(os.environ, {"STRIPE_KEY": "s", "RATE_TABLE": "t"}):
            names = replay(body, body, env=["RATE_TABLE"]).rows[0].base
        self.assertNotIn("STRIPE_KEY", names)
        self.assertIn("RATE_TABLE", names)

    def test_head_cannot_see_base(self):
        find = ("import glob, os, tempfile\ndef f(x):\n    return len([p for p in "
                "glob.glob(tempfile.gettempdir() + '/vernacular-*/checkout/m.py')\n"
                "        if open(p).read().startswith('# {}')])\n")
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"TMPDIR": td}), \
                mock.patch.object(tempfile, "tempdir", td):
            d = replay("# base\n" + find.format("base"), "# head\n" + find.format("base"))
        self.assertEqual((d.rows[0].base, d.rows[0].head), (1, 0))

    def test_checkout_path_in_a_result_is_not_a_change(self):
        self.assertFalse(replay(returns("__file__"), returns("__file__ + ''")).needs_review)

    @unittest.skipUnless(hasattr(os, "killpg"), "needs process groups")
    def test_leftover_processes_are_stopped(self):
        with tempfile.TemporaryDirectory() as td:
            pid = Path(td) / "pid"
            body = ("import subprocess\ndef f(x):\n    p = subprocess.Popen(['sleep', '60'], "
                    f"stdout=-3, stderr=-3)\n    open({str(pid)!r}, 'w').write(str(p.pid))\n")
            with contextlib.suppress(RuntimeError):
                replay(body, body, replays=2)
            time.sleep(0.2)
            state = subprocess.run(["ps", "-o", "stat=", "-p", pid.read_text()],
                                   capture_output=True, text=True).stdout.strip()
        self.assertIn(state[:1], ("", "Z"))

    def test_repo_hooks_do_not_run_and_nothing_is_left(self):
        with tempfile.TemporaryDirectory() as td:
            repo = git_repo(td, {"m.py": returns("1")}, {"m.py": returns("2")})
            ran = Path(td) / "ran"
            hook = repo / ".git/hooks/post-checkout"
            hook.parent.mkdir(exist_ok=True)
            hook.write_text(f"#!/bin/sh\ntouch {ran}\n")
            hook.chmod(0o755)
            self.assertEqual(git_diff(repo).rows[0].delta, 1)
            self.assertFalse(ran.exists())
            self.assertFalse((repo / ".git/worktrees").exists())


class TestRenamed(unittest.TestCase):
    def test_base_function(self):
        with tempfile.TemporaryDirectory() as td:
            repo = git_repo(td, {"old.py": "def g(x):\n    return 1\n"}, {"m.py": returns("2")})
            with self.assertRaisesRegex(RuntimeError, "set base-function"):
                git_diff(repo)
            self.assertEqual(git_diff(repo, base_function="old:g").rows[0].delta, 1)


class TestBadInput(unittest.TestCase):
    def test_corpus_errors(self):
        for text in ('{"a": 1}', '[{"args": 5}]', '[{"args": {"a": 1}}]', '[{"args": "abc"}]',
                     '[{"args": [1], "kwargs": [1]}]', '[{"args": [1], "group": ["CA"]}]',
                     '[{"args": [1], "grp": "CA"}]', "[", ""):
            with self.subTest(text), tempfile.TemporaryDirectory() as td:
                path = Path(td) / "c.json"
                path.write_text(text)
                with self.assertRaises(ValueError):
                    load_corpus(path)

    def test_number_groups_become_text(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "c.json"
            path.write_text('[{"args": [1], "group": 5}, {"args": [1], "group": "CA"}]')
            items = load_corpus(path)
        self.assertEqual([i.group for i in items], ["5", "CA"])
        render_markdown(replay(returns("1"), returns("1"), items))

    def test_cli_never_exits_1_on_an_error(self):
        with tempfile.TemporaryDirectory() as td:
            latin = Path(td) / "latin.yml"
            latin.write_bytes("function: a:b\nsynthetic: orders\n# caf\xe9\n".encode("latin-1"))
            nulls = Path(td) / "nulls.json"
            nulls.write_text('{"replayed": null}')
            good = Path(td) / "good.json"
            good.write_text('{"replayed": 1}')
            run = ["--repo", td, "--base", "a", "--head", "b"]
            for argv in (["run", "--config", str(latin), *run],
                         ["run", "--config", f"{td}/missing.yml", *run],
                         ["weekly", str(nulls)], ["weekly", str(good), "--out", f"{td}/no/such/dir.md"]):
                with self.subTest(argv), contextlib.redirect_stderr(io.StringIO()) as err:
                    self.assertEqual(main(argv), 2)
                    self.assertTrue(err.getvalue().startswith("error: "))


class TestSyntheticEdges(unittest.TestCase):
    def test_half_cent_subtotals_are_present(self):
        from vernacular.behavior import synthetic_orders
        edges = [i.args[0]["subtotal"] for i in synthetic_orders(90) if i.label == "half-cent boundary"]
        self.assertEqual(sorted(set(edges)), [10.005, 99.995])


class TestCorpusItemDefaults(unittest.TestCase):
    def test_kwargs_group(self):
        d = replay("def f(state): return 1\n", "def f(state): return 2\n",
                   [CorpusItem([], {"state": "CA"}, "CA")])
        self.assertEqual(d.stats()["groups"]["CA"]["changed"], 1)


if __name__ == "__main__":
    unittest.main()
