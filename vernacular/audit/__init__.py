"""Vernacular agent reuse audit (G3 lead magnet).

`python -m vernacular.audit <git-url-or-path> [--since DATE] [--out report.html]`

STATIC ONLY: the scanned repository is never imported, installed, built or executed. The audit reads git
objects (log / ls-tree / cat-file / blame) and parses Python text with `ast` and `tokenize`.
"""
