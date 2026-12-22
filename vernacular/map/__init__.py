"""Vernacular Map: compact, retrieval-ranked interface list injected at turn start.

Public API
----------
build_map(workspace, requirement, mode="ranked") -> MapResult   # v2: self + repo sections
pre_turn(context) -> str            # harness hook (see adapter.py for the context dict)
vmap_search(workspace, terms)       # the on-demand `vmap <terms>` command (adapter.MapHooks)
shown_qnames(hook_notes)            # qname -> where it was shown this turn (triage)
"""
from .index import Entry, Index, build_index
from .retrieve import (RankConfig, Selection, estimate_tokens, rank, select,
                       select_sections)
from .render import HEADER, HEADER_V2, entry_line, render, render_sections
from .adapter import MapResult, build_map, pre_turn, shown_qnames, vmap_search

__all__ = [
    "Entry", "Index", "build_index", "RankConfig", "Selection", "estimate_tokens",
    "rank", "select", "select_sections", "HEADER", "HEADER_V2", "entry_line", "render",
    "render_sections", "MapResult", "build_map", "pre_turn", "shown_qnames", "vmap_search",
]
