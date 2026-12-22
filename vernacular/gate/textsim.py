"""Normalized-token text similarity (V6 method) for the Gate's confidence tiers (G2).

A function's source is reduced to its body as ``ast.unparse`` sees it (decorators and docstring
dropped, name normalized), tokenized, and every identifier / string / number is replaced by a
class token (ID, STR, NUM). Similarity is ``difflib.SequenceMatcher.ratio`` on the token lists.
Renames are invisible to it; structural rewrites (loop <-> comprehension, reordered branches,
different idioms) lower it.
"""
from __future__ import annotations

import ast
import io
import keyword
import textwrap
import tokenize
from difflib import SequenceMatcher
from functools import lru_cache

_KEEP = frozenset(("self", "cls", "None", "True", "False"))


def _toks(text: str) -> list[str]:
    out = []
    try:
        for t in tokenize.generate_tokens(io.StringIO(text).readline):
            if t.type in (tokenize.COMMENT, tokenize.NL, tokenize.NEWLINE, tokenize.ENDMARKER):
                continue
            if t.type in (tokenize.INDENT, tokenize.DEDENT):
                out.append("<I>" if t.type == tokenize.INDENT else "<D>")
                continue
            out.append(t.string)
    except (tokenize.TokenError, IndentationError, SyntaxError):
        return text.split()
    return out


def _norm(ts: list[str]) -> list[str]:
    o = []
    for t in ts:
        if t and (t[0].isalpha() or t[0] == "_") and not keyword.iskeyword(t) and t not in _KEEP:
            o.append("ID")
        elif t and (t[0] in "\"'" or t[:2].lower() in ("f'", 'f"', "b'", 'b"', "r'", 'r"')):
            o.append("STR")
        elif t and t[0].isdigit():
            o.append("NUM")
        else:
            o.append(t)
    return o


@lru_cache(maxsize=4096)
def tokens(src: str) -> tuple[str, ...]:
    """Normalized tokens of the first function in ``src``."""
    try:
        tree = ast.parse(textwrap.dedent(src))
        fn = next(n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)))
        fn.decorator_list = []
        fn.name = "F"
        b = fn.body
        if len(b) > 1 and isinstance(b[0], ast.Expr) and isinstance(getattr(b[0], "value", None), ast.Constant) \
                and isinstance(b[0].value.value, str):
            fn.body = b[1:]
        src = ast.unparse(fn)
    except Exception:  # noqa: BLE001 - fall back to raw text
        pass
    return tuple(_norm(_toks(src)))


def ratio(a_src: str, b_src: str) -> float:
    a, b = tokens(a_src), tokens(b_src)
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b, autojunk=False).ratio()
