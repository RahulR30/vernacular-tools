"""Sandboxing, verdict guards, batched checks, and the detect() entry point."""
import os
import shutil
import textwrap
import time

import pytest

from vernacular.gate import detect as D
from vernacular.gate import inputs as inp
from vernacular.gate.equiv import (EQUIVALENT, INCONCLUSIVE, NOT_EQUIVALENT, FuncRef,
                                   check_equivalence, check_many, compare_functions)


def src(code, name):
    return FuncRef(source=textwrap.dedent(code), name=name)


F_SUM = "def f(values):\n    return sum(values)\n"


def test_per_call_timeout_is_skip_not_crash():
    g = src("def g(values):\n    while True:\n        pass\n", "g")
    v = check_equivalence(g, src(F_SUM, "f"), timeout=60, per_call_timeout=0.2, max_inputs=5)
    assert v.status == INCONCLUSIVE and v.n_skipped >= 1


def test_hard_crash_is_contained():
    g = src("import os\ndef g(values):\n    os._exit(3)\n", "g")
    v = check_equivalence(g, src(F_SUM, "f"), timeout=30)
    assert v.status == INCONCLUSIVE and "crash" in " ".join(v.notes)


def test_wall_timeout():
    g = src("import time\ndef g(values):\n    time.sleep(100)\n", "g")
    t0 = time.time()
    v = check_equivalence(g, src(F_SUM, "f"), timeout=4, per_call_timeout=0)
    assert v.status == INCONCLUSIVE and time.time() - t0 < 15


def test_probe_writes_land_in_scratch_cwd(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    w = "def f(name):\n    open(name, 'w').write('x')\n    return len(name)\n"
    check_equivalence(src(w, "f"), src(w, "f"), timeout=30)
    assert list(tmp_path.iterdir()) == []


def test_both_raise_same_type_agree_but_are_not_evidence():
    f = lambda x: 1 / 0  # noqa: E731
    g = lambda x: [][1]  # noqa: E731
    h = lambda x: 2 / 0  # noqa: E731
    assert compare_functions(h, f).status == INCONCLUSIVE
    assert compare_functions(g, f).status != EQUIVALENT


def test_constant_outputs_are_inconclusive():
    def f(x):
        return 7

    def g(values):
        return 7
    v = compare_functions(g, f)
    assert v.status == INCONCLUSIVE and "constant" in " ".join(v.notes)


def test_nullary_functions():
    import seaborn.utils as su
    g = src("import matplotlib as mpl\ndef colors():\n"
            "    return [d['color'] for d in mpl.rcParams['axes.prop_cycle']]\n", "colors")
    assert check_equivalence(g, FuncRef("seaborn.utils.get_color_cycle"), timeout=60).status == EQUIVALENT
    assert su.get_color_cycle()


def test_plotting_outputs_are_opaque():
    g = src("import matplotlib.pyplot as plt\ndef g(x):\n    ax = plt.figure().subplots()\n"
            "    ax.plot(x)\n    return ax\n", "g")
    f = src("import matplotlib.pyplot as plt\ndef f(x):\n    fig, ax = plt.subplots()\n"
            "    ax.scatter(range(len(x)), x)\n    return ax\n", "f")
    assert check_equivalence(g, f, timeout=60).status == INCONCLUSIVE


def test_inplace_functions_compare_mutated_args():
    def f(lst):
        lst.append(len(lst))

    def g(lst):
        lst.extend([len(lst)])

    def h(lst):
        lst.insert(0, len(lst))
    hv = [{"lst": [3, 1, 2]}, {"lst": [5, 4]}, {"lst": [2, 9, 1, 0]}]
    assert compare_functions(g, f, hv).status == EQUIVALENT
    v = compare_functions(h, f, hv)
    assert v.status == NOT_EQUIVALENT and "after call" in v.counterexample["reason"]


def test_inplace_sort_nan_difference_is_found():
    # ndarray.sort puts NaN last; sorted() on NaN is order-dependent: a real difference
    def f(lst):
        lst.sort()

    def g(lst):
        lst[:] = sorted(lst)
    assert compare_functions(g, f).status == NOT_EQUIVALENT


def test_nondeterminism_is_seeded():
    def f(n):
        import numpy as np
        return np.random.rand(int(n)).round(6)

    def g(n):
        import numpy as np
        return np.random.random(int(n)).round(6)
    assert compare_functions(g, f).status == EQUIVALENT


def test_check_many_partial_results_survive_timeout():
    good = (src("def g(a, b):\n    return a * b\n", "g"), src("def f(x, y):\n    return y * x\n", "f"))
    hang = (src("import time\ndef g(values):\n    time.sleep(100)\n", "g"), src(F_SUM, "f"))
    vs = check_many([good, hang], timeout=8, per_pair_s=60, per_call_timeout=0)
    assert vs[0].status == EQUIVALENT
    assert vs[1].status == INCONCLUSIVE and "timeout" in " ".join(vs[1].notes)


# ------------------------------------------------------------------- detect()

@pytest.fixture(scope="module")
def workspaces(tmp_path_factory):
    import seaborn
    base = tmp_path_factory.mktemp("ws")
    before, after = base / "before", base / "after"
    pkg = os.path.dirname(seaborn.__file__)
    shutil.copytree(pkg, before / "seaborn", ignore=shutil.ignore_patterns("__pycache__", "tests"))
    (before / "ext").mkdir()
    (before / "ext" / "__init__.py").write_text("")
    (before / "ext" / "stats.py").write_text(textwrap.dedent("""
        def spread(values):
            vals = sorted(v for v in values if v == v)
            return vals[-1] - vals[0]
    """))
    shutil.copytree(before, after)
    (after / "ext" / "colors.py").write_text(textwrap.dedent("""
        import colorsys
        import matplotlib.colors as mc


        def fade(c, amount):
            \"\"\"Reduce the saturation of a color.\"\"\"
            if not 0 <= amount <= 1:
                raise ValueError("amount")
            h, l, s = colorsys.rgb_to_hls(*mc.to_rgb(c))
            return colorsys.hls_to_rgb(h, l, s * amount)


        def value_range(xs):
            import numpy as np
            a = np.asarray(xs, dtype=float)
            return float(np.nanmax(a) - np.nanmin(a))


        def shout(text):
            return text.upper() + "!"
    """))
    return before, after


def test_detect_finds_repo_and_self_duplicates(workspaces):
    from vernacular.gate.hook import Duplicate
    before, after = workspaces
    t0 = time.time()
    out = D.detect(before, after, ["ext.colors.fade", "ext.colors.value_range", "ext.colors.shout"])
    assert time.time() - t0 < 60
    assert all(isinstance(d, Duplicate) for d in out)
    found = {(d.g_qname, d.f_qname) for d in out}
    assert ("ext.colors.fade", "seaborn.utils.desaturate") in found
    assert ("ext.colors.value_range", "ext.stats.spread") in found
    assert not any(g == "ext.colors.shout" for g, _ in found)
    ev = next(d.evidence for d in out if d.f_qname == "seaborn.utils.desaturate")
    assert ev["n_agree"] == ev["n_total"] >= 3 and 0 < ev["score"] < 1
    assert ev["example"]["source"] == "synth" and ev["example"]["call"].startswith("desaturate(")


def test_detect_uses_turn_start_version_of_changed_f(workspaces, tmp_path):
    before, after = workspaces
    after2 = tmp_path / "after2"
    shutil.copytree(after, after2)
    # agent rewrote its earlier helper this turn: f must be the turn-start version
    (after2 / "ext" / "stats.py").write_text("def spread(values):\n    return 0\n")
    out = D.detect(before, after2, ["ext.colors.value_range"])
    assert any(d.f_qname == "ext.stats.spread" for d in out)


def test_detect_hook_integration(workspaces):
    from vernacular.gate.hook import _call_detector
    before, after = workspaces
    out = _call_detector(D.detect, before, after, ["ext.colors.shout"])
    assert out == []
