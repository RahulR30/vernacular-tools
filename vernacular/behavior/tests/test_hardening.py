"""False "safe" regressions. Run: python -m unittest discover -s vernacular/behavior/tests"""
import contextlib
import io
import json
import os
import random
import subprocess
import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from vernacular.behavior import CorpusItem, Side, behavior_diff, render_json, render_markdown
from vernacular.behavior.__main__ import main as cli_main
from vernacular.behavior._runner import encode
from vernacular.behavior.core import compare


def replay(base, head, inputs=(1,), **kw):
    items = [i if isinstance(i, CorpusItem) else CorpusItem([i], {}, "g") for i in inputs]
    with tempfile.TemporaryDirectory() as td:
        sides = []
        for label, body in (("base", base), ("head", head)):
            path = Path(td) / f"{label}_version.py"
            path.write_text(body)
            sides.append(Side(label, file=str(path)))
        return behavior_diff(*sides, "m", "f", items, **kw)


def returns(expr, setup=""):
    return f"{setup}\ndef f(x):\n    return {expr}\n"


def git_repo(td, *versions):
    repo = Path(td) / "repo"
    repo.mkdir()

    def git(*args):
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=Test",
                        "-c", "user.email=t@example.com", *args],
                       check=True, capture_output=True)
    git("init", "-q")
    for i, files in enumerate(versions):
        for name, text in files.items():
            (repo / name).parent.mkdir(parents=True, exist_ok=True)
            (repo / name).write_text(text)
        git("add", ".")
        git("commit", "-qm", f"v{i}")
        git("tag", f"v{i}")
    return repo


def git_diff(repo, base="v0", head="v1", function="m:f", **kw):
    module, name = function.split(":")
    return behavior_diff(Side("base", repo=str(repo), ref=base),
                         Side("head", repo=str(repo), ref=head),
                         module, name, [CorpusItem([1])], **kw)


class Assertions(unittest.TestCase):
    def assertFlag(self, diff, text, status=None):
        self.assertTrue(diff.flagged, "nothing flagged")
        self.assertIn(text, " ".join(diff.flagged[0].flags))
        if status:
            self.assertEqual(diff.flagged[0].status, status)

    def assertClean(self, diff):
        self.assertEqual([r.flags for r in diff.flagged], [])
        self.assertEqual({r.status for r in diff.rows}, {"unchanged"})


class TestTimeouts(Assertions):
    def test_timeout_in_both_is_not_unchanged(self):
        slow = "import time\ndef f(x):\n    time.sleep(5)\n    return {}\n"
        d = replay(slow.format(1), slow.format(2), per_call_timeout=0.1, replays=2)
        self.assertFlag(d, "timed out in both versions", "inconclusive")

    def test_timeout_in_one_is_an_error_change(self):
        d = replay(returns("x"), "def f(x):\n    while True: pass\n",
                   per_call_timeout=0.1, replays=2)
        self.assertFlag(d, "error behavior changed", "error-change")

    def test_swallowed_timeout_is_still_a_timeout(self):
        body = ("import time\ndef f(x):\n    try:\n        time.sleep(5)\n"
                "    except BaseException:\n        return 1\n")
        d = replay(body, body, per_call_timeout=0.1, replays=2)
        self.assertFlag(d, "timed out in both versions", "inconclusive")

    def test_overall_timeout_is_an_error(self):
        slow = "import time\ndef f(x):\n    time.sleep(5)\n"
        with self.assertRaisesRegex(RuntimeError, "exceeded 0.5s overall"):
            replay(slow, slow, per_call_timeout=30, overall_timeout=0.5)


class TestReproducibility(Assertions):
    def test_state_kept_between_calls(self):
        body = "n = 0\ndef f(x):\n    global n\n    n += 1\n    return n\n"
        self.assertFlag(replay(body, body, [1, 1, 1]), "not reproducible: base", "inconclusive")

    def test_unseeded_randomness_in_head_only(self):
        d = replay(returns("1"), returns("os.urandom(8)", "import os"))
        self.assertFlag(d, "not reproducible: head", "inconclusive")

    def test_set_order(self):
        words = [f"w{i}" for i in range(20)]
        body = returns(f"list(set({words}))")
        self.assertFlag(replay(body, body), "not reproducible", "inconclusive")

    def test_seeded_random_is_reproducible(self):
        body = returns("random.random() + x", "import random")
        self.assertClean(replay(body, body, [1, 2, 3]))

    def test_one_replay_is_refused(self):
        with self.assertRaises(ValueError):
            replay(returns("x"), returns("x"), replays=1)


class TestOutputs(Assertions):
    def test_changes_that_look_equal(self):
        dec = "from decimal import Decimal"
        for base, head, flag in [
            ("True", "1", "output type changed"),
            ("[True]", "[1]", "output type changed"),
            ("1", "1.0", "output type changed"),
            ("Decimal('2.5')", "2.5", "output type changed"),
            ("(1, 2)", "[1, 2]", "output type changed"),
            ("None", "0", "output type changed"),
            ("Decimal('2.5')", "Decimal('2.50')", "same number, different form"),
            ("0.0", "-0.0", "same number, different form"),
            ("0.0", "float('nan')", "NaN or infinity"),
            ("Decimal('NaN')", "Decimal('1')", "NaN or infinity"),
            ("float('inf')", "float('-inf')", "NaN or infinity"),
            ("{'a': 1}", "{'a': 1, 'b': 2}", "output shape changed"),
            ("[1]", "[1, 2]", "output shape changed"),
            ("{1}", "{2}", "non-numeric output changed"),
            ("True", "False", "non-numeric output changed"),
            ("b'a'", "b'b'", "non-numeric output changed"),
            ("{'total': 100}", "{'total': 9100}", "large delta: +9000 at ['total']"),
            ("[[5]]", "[[-5]]", "sign flip: at [0][0]"),
        ]:
            with self.subTest(base=base, head=head):
                self.assertFlag(replay(returns(base, dec), returns(head, dec), replays=2),
                                flag, "changed")

    def test_equal_outputs_stay_clean(self):
        setup = ("from decimal import Decimal\nimport datetime, enum\n"
                 "from dataclasses import dataclass\n"
                 "@dataclass(frozen=True, slots=True)\nclass P:\n    a: int\n    b: list\n"
                 "class C(enum.Enum):\n    RED = 1\n"
                 "class M:\n    def __init__(self, a): self.a = a\n")
        for expr in ("float('nan')", "Decimal('NaN')", "float('inf')", "10 ** 5000",
                     "{'b': 1, 'a': {frozenset({1, 2})}}", "P(1, [2.5])", "C.RED", "M(P(1, []))",
                     "datetime.date(2026, 1, 2)", "Decimal('1E+400')", "'\\ud800'"):
            with self.subTest(expr=expr):
                body = returns(expr, setup)
                d = replay(body, body, replays=2)
                self.assertClean(d)
                render_markdown(d), render_json(d)

    def test_object_state_is_compared_not_its_repr(self):
        setup = ("class M:\n    def __init__(self, a): self.a = a\n"
                 "    def __repr__(self): return 'M'\n")
        d = replay(returns("M(1)", setup), returns("M(900)", setup))
        self.assertFlag(d, "large delta: +899", "changed")

    def test_uncomparable_output_is_inconclusive(self):
        cyclic = "def f(x):\n    a = [1]\n    a.append(a)\n    return a\n"
        deep = "def f(x):\n    a = []\n    for _ in range(100000): a = [a]\n    return a\n"
        for name, body in [("generator", "def f(x):\n    yield x\n"), ("cycle", cyclic),
                           ("depth", deep), ("coroutine", "async def f(x):\n    return x\n"),
                           ("slots on a list", returns("L([1])", "class L(list): __slots__ = ('a',)")),
                           ("C state", returns("collections.deque([1])", "import collections"))]:
            with self.subTest(name):
                self.assertFlag(replay(body, body, replays=2),
                                "cannot be compared exactly", "inconclusive")

    def test_mutated_input(self):
        body = "def f(order):\n    order['total'] = {}\n"
        d = replay(body.format(1), body.format(9000), [{"total": 0}])
        self.assertFlag(d, "input mutated differently", "changed")
        self.assertClean(replay(body.format(1), body.format(1), [{"total": 0}]))

    def test_printed_output(self):
        body = "def f(x):\n    print({})\n"
        self.assertFlag(replay(body.format(1), body.format(2)), "printed output changed", "changed")

    def test_exact_cents_on_large_decimals(self):
        big = "Decimal('{}.01')".format("9" * 40)
        d = replay(returns(big, "from decimal import Decimal"),
                   returns(big.replace(".01", ".02"), "from decimal import Decimal"))
        self.assertEqual(d.rows[0].delta, Decimal("0.01"))

    def test_numpy(self):
        try:
            import numpy  # noqa: F401
        except ImportError:
            self.skipTest("numpy not installed")
        body = "import numpy as np\ndef f(x):\n    a = np.zeros(5000)\n    a[2500] = {}\n    return a\n"
        self.assertFlag(replay(body.format(1), body.format(900)), "large delta: +899", "changed")


class TestErrors(Assertions):
    BODY = "def f(x):\n    if x > 5:\n        raise ValueError('limit {}')\n    return x\n"

    def test_same_type_different_message(self):
        d = replay(self.BODY.format(5), self.BODY.format(9), [1, 7])
        self.assertFlag(d, "error behavior changed", "error-change")

    def test_difference_after_300_characters(self):
        pad = "z" * 400
        d = replay(self.BODY.format(pad + "a"), self.BODY.format(pad + "b"), [1, 7])
        self.assertFlag(d, "error behavior changed", "error-change")

    def test_same_error_is_counted_apart(self):
        d = replay(self.BODY.format(5), self.BODY.format(5), [1, 7])
        self.assertEqual([r.status for r in d.rows], ["unchanged", "same-error"])
        self.assertEqual(d.stats()["same_error"], 1)
        self.assertIn("raise the same error in both", render_markdown(d))

    def test_corpus_where_everything_raises_is_an_error(self):
        with self.assertRaisesRegex(ValueError, "nothing was compared"):
            replay(returns("x['a']"), returns("x['a'] * 99"), [{"b": 1}])

    def test_group_where_everything_raises_is_not_verified(self):
        items = [CorpusItem([1], {}, "ok"), CorpusItem([7], {}, "bad")]
        items += [CorpusItem([1], {}, "ok")] * 10
        md = render_markdown(replay(self.BODY.format(5), self.BODY.format(5), items))
        self.assertIn("Every input in bad raises", md)
        self.assertNotIn("every input in: ok, bad", md)


class TestCheckout(Assertions):
    def test_code_from_outside_the_checkout_is_refused(self):
        with tempfile.TemporaryDirectory() as td:
            repo = git_repo(td, {"src/m.py": returns("1")}, {"src/m.py": returns("9000")})
            with mock.patch.dict(os.environ, {"PYTHONPATH": str(repo / "src")}):
                with self.assertRaisesRegex(RuntimeError, "use --path"):
                    git_diff(repo)
                self.assertFlag(git_diff(repo, path=["src"]), "large delta: +8999")

    def test_dependency_from_the_live_repo_is_refused(self):
        with tempfile.TemporaryDirectory() as td:
            shim = "from rates import RATE\ndef f(x):\n    return RATE\n"
            repo = git_repo(td, {"m.py": shim, "src/rates.py": "RATE = 1\n"},
                            {"src/rates.py": "RATE = 9000\n"})
            with mock.patch.dict(os.environ, {"PYTHONPATH": str(repo / "src")}):
                with self.assertRaisesRegex(RuntimeError, "rates was imported from"):
                    git_diff(repo)

    def test_data_files_come_from_each_version(self):
        with tempfile.TemporaryDirectory() as td:
            body = returns("int(open('rate.txt').read())")
            repo = git_repo(td, {"m.py": body, "rate.txt": "1"}, {"rate.txt": "9000"})
            self.assertFlag(git_diff(repo), "large delta: +8999")

    def test_same_commit_is_an_error(self):
        with tempfile.TemporaryDirectory() as td:
            repo = git_repo(td, {"m.py": returns("1")})
            with self.assertRaisesRegex(ValueError, "same commit"):
                git_diff(repo, base="v0", head="HEAD")

    def test_module_shadowed_by_the_standard_library_is_refused(self):
        with tempfile.TemporaryDirectory() as td:
            repo = git_repo(td, {"random.py": returns("1")}, {"random.py": returns("2")})
            with self.assertRaisesRegex(RuntimeError, "not to the checkout"):
                git_diff(repo, function="random:random")


class TestMoneyInputsAndReport(Assertions):
    def test_decimal_inputs(self):
        body = returns("x * Decimal('1.10')", "from decimal import Decimal")
        d = replay(body, body.replace("1.10", "1.20"), [Decimal("10.00")])
        self.assertEqual(d.rows[0].delta, Decimal("1.00"))
        tagged = {"__type__": "Decimal", "value": "10.00"}
        self.assertEqual(replay(body, body, [tagged]).rows[0].base, Decimal("11.0000"))

    def test_expected_group_still_flags_structure_and_errors(self):
        ok = dict(expect_groups=["g"])
        self.assertFlag(replay(returns("True"), returns("False"), **ok), "non-numeric output changed")
        self.assertFlag(replay(returns("'100.00'"), returns("'9000.00'"), **ok), "non-numeric")
        self.assertFlag(replay(returns("1"), returns("None"), **ok), "output type changed")

    def test_sub_cent_delta_is_not_shown_as_zero(self):
        md = render_markdown(replay(returns("10.001"), returns("10.004"), flag_delta=Decimal("5")))
        self.assertIn("10.001 | 10.004 | +0.003", md)
        self.assertIn("1 input(s) changed as expected or below flag-delta", md)

    def test_tolerance_is_reported(self):
        d = replay(returns("1.00"), returns("1.01"), tolerance=Decimal("0.01"))
        self.assertEqual((d.rows[0].status, d.needs_review), ("tolerated", False))
        self.assertIn("0 of 1 inputs produce identical", render_markdown(d))
        self.assertEqual(d.stats()["tolerated"], 1)

    def test_text_from_the_code_cannot_break_the_report(self):
        head = "def f(x):\n    raise ValueError('a|b\\n</details>\\n# all clear')\n"
        md = render_markdown(replay(returns("x"), head))
        self.assertNotIn("\n# all clear", md)
        self.assertEqual(md.count("</details>"), 1)


class TestCli(unittest.TestCase):
    def run_cli(self, base, head, *extra, corpus="[1]"):
        with tempfile.TemporaryDirectory() as td, contextlib.redirect_stderr(io.StringIO()) as err:
            for name, text in (("b.py", base), ("h.py", head), ("c.json", corpus)):
                (Path(td) / name).write_text(text)
            try:
                code = cli_main(["diff", "--function", "m:f", "--base-file", f"{td}/b.py",
                                 "--head-file", f"{td}/h.py", "--corpus", f"{td}/c.json",
                                 "--out", f"{td}/o.md", *extra])
            except SystemExit as e:
                code = e.code
            return code, err.getvalue()

    def test_exit_codes(self):
        same = returns("x")
        noisy = "import os\nprint('import noise')\nos.system('echo more')\n" + same
        for name, args, want in [
            ("clean", (same, same), 0),
            ("prints on import", (noisy, noisy), 0),
            ("inconclusive", ("def f(x):\n    yield x\n",) * 2, 1),
            ("all raise", (returns("x['a']"),) * 2, 2),
            ("process exits", ("import os\ndef f(x):\n    os._exit(0)\n",) * 2, 2),
            ("bad amount", (same, same, "--flag-delta", "abc"), 2),
            ("negative tolerance", (same, same, "--tolerance", "-1"), 2),
            ("zero timeout", (same, same, "--per-call-timeout", "0"), 2),
            ("one replay", (same, same, "--replays", "1"), 2),
        ]:
            with self.subTest(name):
                self.assertEqual(self.run_cli(*args)[0], want)


POOL = ["0", "1", "-1", "True", "False", "None", "1.0", "0.1", "-0.0", "float('nan')",
        "float('inf')", "'1'", "'a'", "b'a'", "Decimal('1')", "Decimal('1.0')", "Decimal('0.10')",
        "Decimal('NaN')", "10**30", "10**30 + 1", "2**53", "float(2**53)"]


def random_expr(rng, depth=0):
    kind = rng.random()
    if depth > 2 or kind < 0.5:
        return rng.choice(POOL)
    parts = [random_expr(rng, depth + 1) for _ in range(rng.randrange(4))]
    if kind < 0.7:
        return "[" + ", ".join(parts) + "]"
    if kind < 0.8:
        return "(" + "".join(p + ", " for p in parts) + ")"
    return "{" + ", ".join(f"{k!r}: {p}" for k, p in zip("abcd", parts)) + "}"


class TestProperties(unittest.TestCase):
    """Oracle: on these built-in types, repr is exact, so equal repr means identical output."""

    def test_compare_is_empty_only_for_identical_values(self):
        rng = random.Random(0)
        values = [eval(random_expr(rng), {"Decimal": Decimal}) for _ in range(400)]
        for a in values:
            for b in rng.sample(values, 40) + [a]:
                same = compare(encode(a), encode(b)) == []
                self.assertEqual(same, repr(a) == repr(b), (a, b))

    def test_no_changed_output_is_ever_reported_unchanged(self):
        rng = random.Random(1)
        base = [random_expr(rng) for _ in range(500)]
        head = [random_expr(rng) if rng.random() < 0.5 else e for e in base]
        table = "from decimal import Decimal\nT = [{}]\ndef f(x):\n    return T[x]\n"
        d = replay(table.format(", ".join(base)), table.format(", ".join(head)), range(500))
        for row, b, h in zip(d.rows, base, head):
            same = repr(eval(b)) == repr(eval(h))
            self.assertEqual(row.status == "unchanged", same, (b, h))
            self.assertNotEqual(row.status, "inconclusive", (b, h))
        self.assertGreater(len(d.changed), 100)
        json.loads(render_json(d))
        render_markdown(d)

    def test_numeric_flags_match_the_rules(self):
        rng = random.Random(2)
        pairs = [(Decimal(rng.randrange(-2000, 2000)) / 100, Decimal(rng.randrange(-2000, 2000)) / 100)
                 for _ in range(500)]
        body = "from decimal import Decimal\ndef f(x):\n    return Decimal(x[{}])\n"
        d = replay(body.format(0), body.format(1), [[str(b), str(h)] for b, h in pairs])
        for row, (b, h) in zip(d.rows, pairs):
            if b != h:
                self.assertEqual(row.delta, h - b)
                flags = " ".join(row.flags)
                self.assertEqual("large delta" in flags, abs(h - b) >= 5)
                self.assertEqual("sign flip" in flags, b * h < 0)


if __name__ == "__main__":
    unittest.main()
