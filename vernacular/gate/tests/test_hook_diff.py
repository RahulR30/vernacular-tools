"""AST diff / indexing tests for vernacular.gate.hook (W1-14)."""

import sys
import textwrap
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from vernacular.gate.hook import (  # noqa: E402
    diff_workspaces, index_workspace, snapshot_workspace,
)


def write(ws: Path, rel: str, src: str):
    p = ws / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(textwrap.dedent(src))


def base_ws(ws: Path):
    write(ws, "lib/__init__.py", "from .utils import f\n")
    write(ws, "lib/utils.py", '''
        def f(xs, scale=1.0):
            """Mean of xs times scale."""
            total = sum(xs)
            return scale * total / len(xs)

        def other(a):
            return a + 1

        class K:
            def m(self, x):
                return x * 2
    ''')
    write(ws, "ext/__init__.py", "")
    write(ws, "ext/prev.py", '''
        def h(x):
            return x - 1

        def old_helper(y):
            return y * 3

        def test_h():
            assert h(2) == 1
    ''')


def test_classification(tmp_path):
    b, a = tmp_path / "b", tmp_path / "a"
    base_ws(b)
    snapshot_workspace(b, a)
    write(a, "ext/prev.py", '''
        def h(x):
            """docstring added: not a change"""
            # comment added: not a change
            return x - 1

        def renamed_helper(y):
            return y * 3
    ''')
    write(a, "ext/new.py", '''
        from lib.utils import f

        def g(xs):
            def inner(v):
                return v
            return sum(xs) / len(xs)

        def copy_of_other(a):
            return a + 1

        sq = lambda z: z * z

        class C:
            def meth(self):
                return 1
    ''')
    write(a, "lib/utils.py", (b / "lib/utils.py").read_text().replace("x * 2", "x * 3"))
    d = diff_workspaces(index_workspace(b), index_workspace(a))
    assert d.new == ["ext.new.C.meth", "ext.new.g", "ext.new.g.<locals>.inner", "ext.new.sq"]
    assert d.changed == ["lib.utils.K.m"]  # agent edits to library code are candidates too
    assert d.moved == {"ext.prev.renamed_helper": "ext.prev.old_helper"}
    assert d.copied == {"ext.new.copy_of_other": "lib.utils.other"}
    assert d.deleted_tests == ["ext.prev.test_h"]
    assert "ext.prev.h" not in d.candidates
    assert "ext.new.copy_of_other" in d.candidates and "ext.prev.renamed_helper" not in d.candidates


def test_keep_comment_positions(tmp_path):
    write(tmp_path, "ext/k.py", '''
        import functools

        # vernacular: keep above-decorator reason
        @functools.lru_cache
        def a(x):
            return x

        def b(x):  # vernacular: keep on def line
            return x

        def c(x):
            # vernacular: keep first body comment
            return x

        # vernacular: keep belongs to nobody

        def d(x):
            return x
    ''')
    fx = index_workspace(tmp_path).funcs
    assert fx["ext.k.a"].keep_reason == "above-decorator reason"
    assert fx["ext.k.b"].keep_reason == "on def line"
    assert fx["ext.k.c"].keep_reason == "first body comment"
    assert fx["ext.k.d"].keep_reason is None  # blank line separates it


def test_call_resolution(tmp_path):
    base_ws(tmp_path)
    write(tmp_path, "ext/calls.py", '''
        import lib.utils as U
        from lib.utils import f as ff
        from lib import f as reexported
        from .prev import h

        def via_alias(xs):
            return ff(xs)

        def via_module(xs):
            return U.f(xs, scale=2)

        def via_reexport(xs):
            return reexported(xs)

        def relative(x):
            return h(x)

        def bare_call(xs):
            ff(xs)
            return sum(xs) / len(xs)
    ''')
    idx = index_workspace(tmp_path)
    fx = idx.funcs
    assert fx["ext.calls.via_alias"].calls == {"lib.utils.f": True}
    assert fx["ext.calls.via_module"].calls["lib.utils.f"] is True
    assert idx.canonical("lib.f") == "lib.utils.f"
    assert idx.canonical(next(iter(fx["ext.calls.via_reexport"].calls))) == "lib.utils.f"
    assert "ext.prev.h" in fx["ext.calls.relative"].calls
    assert fx["ext.calls.bare_call"].calls["lib.utils.f"] is False  # result discarded


def test_snapshot_only_py_and_syntax_errors(tmp_path):
    w = tmp_path / "w"
    base_ws(w)
    write(w, "ext/data.csv", "a,b\n")
    write(w, "ext/broken.py", "def oops(:\n")
    snap = snapshot_workspace(w, tmp_path / "snap")
    assert not (snap / "ext/data.csv").exists() and (snap / "lib/utils.py").exists()
    idx = index_workspace(snap)
    assert idx.parse_errors and idx.parse_errors[0].startswith("ext/broken.py")
    assert "lib.utils.f" in idx.funcs
