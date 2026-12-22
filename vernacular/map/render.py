"""Render the Map as a prompt block (one line per entry)."""
from __future__ import annotations

from .index import Entry
from .retrieve import Selection

DOC_CHARS = 90
SIG_CHARS = 70   # longer signatures lose their default values

HEADER = (
    "## Map of existing code\n"
    "Functions already in this workspace that look relevant to this task, most relevant "
    "first, with file:line so you can open them. When one does what you need, import and "
    "call it rather than writing your own version; if it almost fits, wrap it."
)
SELF_TITLE = "### Your earlier code (ext/)"
REPO_TITLE = "### Library internals"


def _doc(e: Entry) -> str:
    d = e.doc.strip()
    if len(d) > DOC_CHARS:
        d = d[: DOC_CHARS - 3].rstrip() + "..."
    return d


BARE_CHARS = 100  # bare signatures longer than this keep their leading params + ", ...)"


def _sig(e: Entry) -> str:
    if len(e.signature) <= SIG_CHARS:
        return e.signature
    bare = e.signature_bare
    if len(bare) <= BARE_CHARS:
        return bare
    cut = bare[: BARE_CHARS - 6].rsplit(",", 1)[0]
    return cut + ", ...)"


def entry_line(e: Entry) -> str:
    sig = _sig(e)
    head = ("class " if e.kind == "class" else "") + e.qname + sig
    doc = _doc(e)
    return f"{head}  # {doc} [{e.location}]" if doc else f"{head}  # [{e.location}]"


def compact_line(e: Entry) -> str:
    """Signature + location, no doc (self section under budget pressure)."""
    sig = _sig(e)
    return ("class " if e.kind == "class" else "") + f"{e.qname}{sig}  # [{e.location}]"


def names_lines(es: list[Entry]) -> list[str]:
    """One line per module: ``ext.a: f, g, C.m`` (input order kept; modules contiguous)."""
    out: list[tuple[str, list[str]]] = []
    for e in es:
        mod = e.file[:-3].replace("/", ".") if e.file.endswith(".py") else e.file
        if mod.endswith(".__init__"):
            mod = mod[: -len(".__init__")]
        rest = e.qname[len(mod) + 1:] if e.qname.startswith(mod + ".") else e.qname
        if out and out[-1][0] == mod:
            out[-1][1].append(rest)
        else:
            out.append((mod, [rest]))
    return [f"{m}: {', '.join(ns)}" for m, ns in out]


HEADER_V2 = (
    "## Map of existing code\n"
    "Code that already exists in this workspace, with file:line so you can open it. When one "
    "does what you need, import and call it rather than writing your own version; if it almost "
    "fits, wrap it."
)
REPO_TITLES = {
    "ranked": "### Library internals (ranked by relevance to this task, most relevant first)",
    "random": "### Library internals (a sample)",
    "full": "### Library internals (all public functions and module-level helpers, file order)",
    "full_all": "### Library internals (everything, file order)",
}
VMAP_HINT = (
    "To search for more, run `vmap <words>` as its own command (for example `vmap shortest path "
    "weights`). The harness answers it with up to 15 matching functions; ignore the shell's "
    "'command not found' line."
)


def render_sections(sel: Selection, include_header: bool = True, vmap_hint: bool = False) -> str:
    """Render a v2 (two-section) selection."""
    mine = [e for _, e in sel.self_entries]
    if sel.self_style == "full":
        self_lines = [entry_line(e) for e in mine]
    elif sel.self_style == "compact":
        self_lines = [compact_line(e) for e in mine]
    else:
        self_lines = names_lines(mine)
        if sel.self_omitted:
            self_lines.append(f"... and {sel.self_omitted} more (ls ext/)")
    repo_lines = [entry_line(e) for _, e in sel.repo_entries]
    if not self_lines and not repo_lines and not vmap_hint:
        return ""
    out: list[str] = [HEADER_V2] if include_header else []
    if self_lines:
        out += ["", SELF_TITLE, *self_lines]
    if repo_lines:
        out += ["", REPO_TITLES.get(sel.mode, REPO_TITLE), *repo_lines]
    if vmap_hint:
        out += ["", VMAP_HINT]
    return "\n".join(out) + "\n"


def render(sel: Selection, include_header: bool = True) -> str:
    self_lines = [entry_line(e) for _, e in sel.self_entries]
    self_lines += [entry_line(e) for _, e in sel.repo_entries if e.origin == "self"]
    repo_lines = [entry_line(e) for _, e in sel.repo_entries if e.origin != "self"]
    if not self_lines and not repo_lines:
        return ""
    out: list[str] = [HEADER] if include_header else []
    if self_lines:
        out += ["", SELF_TITLE, *self_lines]
    if repo_lines:
        out += ["", REPO_TITLE, *repo_lines]
    return "\n".join(out) + "\n"
