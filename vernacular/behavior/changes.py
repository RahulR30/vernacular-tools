"""Static view of a code change: which statements changed, and what they can affect.

Parses, never imports. Names are matched across files without resolving them, so it
over-approximates. getattr with a string and registration decorators are not followed.
"""
from __future__ import annotations

import ast
from collections import defaultdict
from collections.abc import Iterable, Iterator
from difflib import SequenceMatcher
from typing import NamedTuple

BLOCKS = ("body", "handlers", "orelse", "finalbody", "cases")
FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
CONSTRUCTORS = {"__init__", "__new__", "__post_init__"}


class Statement(NamedTuple):
    key: tuple                # equal keys: same code, whatever the formatting
    owners: frozenset[str]    # names whose behavior this statement defines
    uses: frozenset[str]
    lines: range              # without nested blocks
    called: bool              # inside a function, so importing the file does not run it
    shared: bool              # on its condition's line, so a line trace cannot tell if it ran


def _dump(value) -> object:
    if isinstance(value, ast.AST):
        return ast.dump(value)
    return tuple(map(_dump, value)) if isinstance(value, list) else repr(value)


def _header(node: ast.AST) -> list[tuple[str, object]]:
    return [(name, value) for name, value in ast.iter_fields(node) if name not in BLOCKS]


def _header_nodes(node: ast.AST) -> Iterator[ast.AST]:
    for _, value in _header(node):
        for part in value if isinstance(value, list) else [value]:
            if isinstance(part, ast.AST):
                yield from ast.walk(part)


def _uses(node: ast.AST) -> set[str]:
    names = set()
    for part in _header_nodes(node):
        if isinstance(part, ast.Name):
            names.add(part.id)
        elif isinstance(part, ast.Attribute):
            names.add(part.attr)
        elif isinstance(part, ast.alias):
            names.add(part.name.rpartition(".")[2])
    return names


def _defines(node: ast.AST) -> set[str]:
    if isinstance(node, (*FUNCTIONS, ast.ClassDef)):
        return {node.name}
    names = set()
    for part in _header_nodes(node):
        if isinstance(part, ast.Name) and not isinstance(part.ctx, ast.Load):
            names.add(part.id)
        elif isinstance(part, ast.alias):
            names.add((part.asname or part.name).partition(".")[0])
        elif isinstance(part, (ast.Subscript, ast.Attribute)) and not isinstance(part.ctx, ast.Load):
            names |= {n.id for n in ast.walk(part.value) if isinstance(n, ast.Name)}
    return names


def _span(node: ast.AST) -> range:
    place = node.pattern if isinstance(node, ast.match_case) else node
    nested = [_span(child).start for block in BLOCKS for child in getattr(node, block, [])]
    return range(place.lineno, max(place.lineno, min(nested) - 1 if nested else place.end_lineno) + 1)


def _shares_line(parent: ast.AST, node: ast.AST, called: bool) -> bool:
    """Whether the line of a nested statement also runs when the statement does not."""
    if isinstance(parent, (ast.Module, ast.ClassDef)) or isinstance(parent, FUNCTIONS) and not called:
        return False
    ends = [getattr(part, "end_lineno", 0) for part in _header_nodes(parent)]
    return _span(node).start <= max(_span(parent).start, *ends, 0)


class Module:
    """The statements of one file, and the classes it defines."""

    def __init__(self, source: str | bytes):
        self.statements: list[Statement] = []
        self.members: dict[str, set[str]] = defaultdict(set)
        self.bases: dict[str, set[str]] = {}
        self.methods: set[str] = set()
        self._walk(ast.parse(source), 0, None, None)
        self.executable = _code_lines(compile(source, "<module>", "exec", dont_inherit=True))

    def _walk(self, parent: ast.AST, depth: int, cls: str | None, function: str | None,
              in_call: bool = False) -> None:
        """in_call: the parent itself runs inside a function."""
        for block in BLOCKS:
            for node in getattr(parent, block, []):
                if isinstance(node, ast.If) and "TYPE_CHECKING" in _uses(node):
                    continue
                owners = {function} if function else {
                    f"{cls}.{name}" if cls else name for name in _defines(node)}
                if cls and not function:
                    self.members[cls] |= owners
                    if isinstance(node, FUNCTIONS):
                        self.methods |= owners
                self.statements.append(Statement(
                    (depth, block, type(node).__name__, _dump([v for _, v in _header(node)])),
                    frozenset(owners), frozenset(_uses(node)), _span(node),
                    function is not None, block == "body" and _shares_line(parent, node, in_call)))
                if isinstance(node, ast.ClassDef):
                    self.bases[node.name] = _uses(node)
                    self._walk(node, depth + 1, node.name, None)
                elif isinstance(node, FUNCTIONS):
                    name = f"{cls}.{node.name}" if cls and not function else node.name
                    self._walk(node, depth + 1, cls, name, function is not None)
                else:
                    self._walk(node, depth + 1, cls, function, function is not None)


def _code_lines(code) -> set[int]:
    lines = {line for _, _, line in code.co_lines() if line}
    for const in code.co_consts:
        if hasattr(const, "co_lines"):
            lines |= _code_lines(const)
    return lines


def changed_statements(base: Module, head: Module) -> tuple[list[Statement], list[Statement]]:
    """Statements only in base, and statements only in head."""
    old, new = base.statements, head.statements
    removed, added = [], []
    matcher = SequenceMatcher(None, [s.key for s in old], [s.key for s in new], autojunk=False)
    for tag, i, j, k, m in matcher.get_opcodes():
        if tag != "equal":
            removed += old[i:j]
            added += new[k:m]
    return removed, added


class Reach:
    """What a name can lead to, through the names its code uses."""

    def __init__(self, modules: Iterable[Module]):
        self.uses: dict[str, set[str]] = defaultdict(set)
        self.members: dict[str, set[str]] = defaultdict(set)
        self.bases: dict[str, set[str]] = defaultdict(set)
        self.methods: set[str] = set()
        for module in modules:
            self.methods |= module.methods
            for statement in module.statements:
                for owner in statement.owners:
                    self.uses[owner] |= statement.uses
            for cls, bases in module.bases.items():
                self.bases[cls] |= bases
            for cls, members in module.members.items():
                self.members[cls] |= members
                for member in members:
                    name = member.rpartition(".")[2]
                    self.uses[cls if name.startswith("__") else name].add(member)

    def names(self, start: Iterable[str]) -> set[str]:
        found, queue = set(), list(start)
        while queue:
            name = queue.pop()
            if name not in found:
                found.add(name)
                queue += self.uses.get(name, ())
        return found

    def class_behavior(self, cls: str) -> set[str]:
        """Everything a finished instance's methods and attributes depend on."""
        family, queue = set(), [cls]
        while queue:
            name = queue.pop()
            if name not in family:
                family.add(name)
                queue += self.bases.get(name, ())
        enum = any(name.endswith(("Enum", "Flag")) for name in family)  # compared by name and value
        return self.names(member for name in family for member in self.members.get(name, ())
                          if member.rpartition(".")[2] not in CONSTRUCTORS
                          and (not enum or member in self.methods))
