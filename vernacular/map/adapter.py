"""Harness adapter: ``pre_turn(context) -> extra_prompt_text``, the ``vmap`` command, and Hooks.

Use with harness/run_chain.py (W1-04):

    --hooks vernacular.map.adapter:map_hooks          # Map v2 (two sections) + `vmap` command
    --hooks vernacular.map.adapter:map_hooks_novmap   # Map v2 without `vmap`
    --hooks vernacular.map.adapter:map_hooks_expand   # Map v2 + vmap + LLM query expansion
                                                      #   (VERNACULAR_MAP_EXPAND_MODEL)
    --hooks vernacular.map.adapter:map_hooks_full     # control: unranked full repo list
    --hooks vernacular.map.adapter:map_hooks_random   # control: random repo entries, same budget
    --hooks vernacular.map.adapter:map_hooks_selfonly # control: ext/ section only
    --hooks vernacular.map.adapter:map_hooks_v1       # W1-15's Map (shared 1500-token budget)
    --hooks vernacular.map.adapter:map_hooks_repoonly # Map v2 repo section + vmap, never a self section

Self section vs harness ``--self-listing`` (W2-08): by default (``self_section="auto"``) the
Map drops its ext/ section when ``ctx.self_listing`` is non-empty, since the requirement
already carries an interface-memory note; the Map then contributes only the repo section
(+ vmap). ``"on"`` always shows it, ``"off"`` never does. The record logs the decision.

Map v2 (W2-05): a self section listing every public ext/ symbol unranked (~600 tokens,
rendered more compactly if needed, never ranked out) and a repo section of library entries
ranked by BM25 over full docstrings + call-graph boost + pseudo-relevance feedback (~1200
tokens). Env: VERNACULAR_MAP_SELF_BUDGET, VERNACULAR_MAP_REPO_BUDGET, VERNACULAR_MAP_MODE,
VERNACULAR_MAP_BUDGET (optional total cap), VERNACULAR_MAP_SEED (random control).

``vmap <terms>``: the agent runs it as a bash command; it fails in the sandbox ("command not
found") and the ``on_action`` hook appends up to 15 matching entries to the observation.
Every query and the qnames it showed are logged to ``ctx.notes`` (-> JSONL ``hook_notes``).
:func:`shown_qnames` merges the turn-start Map and all vmap results for triage
("shown but not read").

``pre_turn`` accepts either the harness ``TurnContext`` (attributes) or a plain
dict with the same keys. Used keys (only ``workspace`` required):

    workspace          path  turn workspace W (CONTRACT.md)
    requirement        str   text of this turn's requirement.md
    requirement_path   path  read if ``requirement`` absent (must be named requirement.md)
    lib                str   library package name (for the expansion prompt)
    chain_id, turn           logging (and the random control's seed)
    notes              list  if present, a record of what was shown is appended
    map_budget_tokens  int   (dict only) total cap in tokens
    map_enabled        bool  (dict only) False -> ""
    map_log_path       path  (dict only) also write the record as JSON

Leakage guard: the Map reads only ``workspace`` (task artefacts such as
reference.py / tests.py / targets.json are skipped, see index.FORBIDDEN_FILES)
and the requirement text (vmap: the agent's own query terms). It never receives a
task dir, reference or targets.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .index import Entry, Index, build_index
from .render import HEADER, HEADER_V2, VMAP_HINT, entry_line, render, render_sections
from .retrieve import (RankConfig, Selection, estimate_tokens, fit_self, rank, select,
                       select_sections, self_pool)


def _env_int(name: str, default: int | None) -> int | None:
    v = os.environ.get(name)
    return int(v) if v else default


DEFAULT_SELF_BUDGET = _env_int("VERNACULAR_MAP_SELF_BUDGET", 600)
DEFAULT_REPO_BUDGET = _env_int("VERNACULAR_MAP_REPO_BUDGET", 1200)
DEFAULT_TOTAL_CAP = _env_int("VERNACULAR_MAP_BUDGET", None)
DEFAULT_MODE = os.environ.get("VERNACULAR_MAP_MODE", "ranked")
V1_BUDGET = 1500
VMAP_K = 15


@dataclass
class MapResult:
    text: str
    selection: Selection
    index: Index
    seconds: float
    expansion: str = ""

    def record(self) -> dict:
        sel = self.selection
        rows = []
        detail_self = sel.self_style if sel.mode != "v1" else "full"
        for section, items in (("self", sel.self_entries), ("repo", sel.repo_entries)):
            for s, e in items:
                rows.append({"qname": e.qname, "origin": e.origin, "section": section,
                             "detail": detail_self if section == "self" else "full",
                             "rank": sel.ranks.get(e.qname), "score": round(s, 4),
                             "location": e.location})
        return {
            "map_version": 1 if sel.mode == "v1" else 2,
            "mode": sel.mode,
            "tokens_est": estimate_tokens(self.text) if self.text else 0,
            "budget": sel.budget,
            "self_budget": sel.self_budget, "repo_budget": sel.repo_budget,
            "self_tokens": sel.self_tokens, "repo_tokens": sel.repo_tokens,
            "self_style": sel.self_style, "self_omitted": sel.self_omitted,
            "n_index": len(self.index.entries),
            "n_shown": len(rows),
            "index_errors": self.index.errors,
            "seconds": round(self.seconds, 3),
            "expansion": self.expansion,
            "prf_terms": sel.info.get("prf_terms", []),
            # exact list of qnames the agent saw at turn start (triage: "shown but not read")
            "shown_qnames": [r["qname"] for r in rows],
            "shown": rows,
        }


def build_map(workspace: str | os.PathLike, requirement: str,
              budget_tokens: int | None = None, cfg: RankConfig | None = None,
              expansion: str = "", *, mode: str | None = None,
              self_budget: int | None = None, repo_budget: int | None = None,
              seed: int = 0, index: Index | None = None, vmap_hint: bool = False,
              ranked: list | None = None) -> MapResult:
    """Build the Map text for workspace W and a requirement.

    ``mode``: "ranked" (v2 default), "full", "full_all", "random", "self_only", or "v1"
    (W1-15's single ranked list with a shared ``budget_tokens`` budget, default 1500).
    For v2 modes ``budget_tokens`` (if given) is a total cap: the self section is fitted
    first, the repo section gets what remains (up to ``repo_budget``)."""
    t0 = time.time()
    mode = mode or DEFAULT_MODE
    idx = index or build_index(workspace)
    if mode == "v1":
        budget = budget_tokens or V1_BUDGET
        entry_budget = max(0, budget - estimate_tokens(HEADER) - 12)  # header + titles
        sel = select(idx.entries, requirement, entry_budget, cfg=cfg or RankConfig.v1(),
                     expansion=expansion)
        sel.budget = budget
        text = render(sel)
    else:
        sb = DEFAULT_SELF_BUDGET if self_budget is None else self_budget
        rb = DEFAULT_REPO_BUDGET if repo_budget is None else repo_budget
        cap = budget_tokens if budget_tokens is not None else DEFAULT_TOTAL_CAP
        if cap is not None:
            from .render import compact_line, names_lines
            fixed = estimate_tokens(HEADER_V2) + 16 + (estimate_tokens(VMAP_HINT) if vmap_hint else 0)
            sb = max(0, min(sb, cap - fixed))
            _, self_tok, _ = fit_self(self_pool(idx.entries), sb, entry_line, compact_line, names_lines)
            rb = max(0, min(rb, cap - fixed - self_tok))
        sel = select_sections(idx.entries, requirement, self_budget=sb, repo_budget=rb, cfg=cfg,
                              mode=mode, expansion=expansion, seed=seed, ranked=ranked)
        text = render_sections(sel, vmap_hint=vmap_hint)
    return MapResult(text=text, selection=sel, index=idx, seconds=time.time() - t0,
                     expansion=expansion)


def _get(ctx: Any, key: str, default=None):
    if isinstance(ctx, dict):
        return ctx.get(key, default)
    return getattr(ctx, key, default)


def _requirement_text(ctx: Any) -> str:
    req = _get(ctx, "requirement")
    if req:
        return str(req)
    p = _get(ctx, "requirement_path")
    if p:
        p = Path(p)
        if p.name != "requirement.md":
            raise ValueError(f"map: refusing to read non-requirement file {p}")
        return p.read_text(encoding="utf-8")
    return ""


def _seed_for(ctx: Any) -> int:
    base = os.environ.get("VERNACULAR_MAP_SEED", "0")
    key = f"{base}|{_get(ctx, 'chain_id')}|{_get(ctx, 'turn')}"
    return int(hashlib.sha256(key.encode()).hexdigest()[:8], 16)


def pre_turn(ctx: Any, expander: Callable[[str, str], str] | None = None,
             budget_tokens: int | None = None, cfg: RankConfig | None = None,
             mode: str | None = None, vmap_hint: bool = False,
             self_budget: int | None = None, repo_budget: int | None = None,
             self_section: str = "auto") -> str:
    if not _get(ctx, "map_enabled", True):
        return ""
    if self_section not in ("auto", "on", "off"):
        raise ValueError(f"self_section must be auto|on|off, got {self_section!r}")
    has_listing = bool(str(_get(ctx, "self_listing", "") or "").strip())
    drop_self = self_section == "off" or (self_section == "auto" and has_listing)
    if drop_self and mode != "v1":
        self_budget = 0
    req = _requirement_text(ctx)
    lib = _get(ctx, "lib") or ""
    expansion = expander(req, lib) if (expander and req) else ""
    budget = budget_tokens or _get(ctx, "map_budget_tokens")
    budget = int(budget) if budget else None
    res = build_map(_get(ctx, "workspace"), req, budget, cfg, expansion, mode=mode,
                    self_budget=self_budget, repo_budget=repo_budget, seed=_seed_for(ctx),
                    vmap_hint=vmap_hint)
    rec = {"hook": "map", "chain_id": _get(ctx, "chain_id"), "turn": _get(ctx, "turn"),
           "self_section": self_section, "harness_self_listing": has_listing,
           "self_section_shown": not drop_self, **res.record()}
    if expander is not None:
        rec["expand_usage"] = getattr(expander, "last_usage", {})
    notes = _get(ctx, "notes")
    if isinstance(notes, list):
        notes.append(rec)
    log = _get(ctx, "map_log_path")
    if log:
        Path(log).parent.mkdir(parents=True, exist_ok=True)
        Path(log).write_text(json.dumps(rec, indent=1))
    return res.text


# ---------------------------------------------------------------- vmap (on-demand search)

# `vmap terms`, also tolerated after `echo`/`:` or as the first command of a && / ; chain.
_VMAP_RE = re.compile(r"^\s*(?:(?:echo|:)\s+)?vmap(?:\s+(?P<terms>[^;&|\n]*))?\s*(?:$|[;&|])")
VMAP_CFG = RankConfig(usage_boost=0.0, module_boost=0.0, graph_boost=0.0)  # a search, not a prior


def parse_vmap(command: str) -> str | None:
    """Query terms if ``command`` is a vmap call (first line only), else None ('' = no terms)."""
    first = (command or "").strip().splitlines()[0] if (command or "").strip() else ""
    m = _VMAP_RE.match(first)
    if not m:
        return None
    return (m.group("terms") or "").strip().strip("'\"").strip()


def vmap_search(workspace: str | os.PathLike, terms: str, k: int = VMAP_K,
                cfg: RankConfig | None = None, index: Index | None = None) -> list[tuple[float, Entry]]:
    """Top-``k`` entries (library and ext/, private included) for free-text ``terms``."""
    idx = index or build_index(workspace)
    if not terms.strip():
        return []
    return [(s, e) for s, e in rank(idx.entries, terms, cfg or VMAP_CFG) if s > 0][:k]


def render_vmap(terms: str, hits: list[tuple[float, Entry]]) -> str:
    if not terms:
        return "[vmap] usage: vmap <words>   e.g. vmap shortest path weights"
    if not hits:
        return f"[vmap] no functions match {terms!r}; try other words (library vocabulary)."
    head = f"[vmap] {len(hits)} functions matching {terms!r} (best first; open with file:line):"
    return "\n".join([head, *(entry_line(e) for _, e in hits)])


class MapHooks:
    """Duck-typed harness.hooks.Hooks: pre_turn (Map), on_action (vmap), no-op on_submit."""

    name = "map"

    def __init__(self, expander: Callable[[str, str], str] | None = None,
                 budget_tokens: int | None = None, cfg: RankConfig | None = None,
                 mode: str | None = None, vmap: bool = True, vmap_k: int = VMAP_K,
                 self_budget: int | None = None, repo_budget: int | None = None,
                 self_section: str = "auto"):
        self.expander, self.budget_tokens, self.cfg = expander, budget_tokens, cfg
        self.mode, self.vmap, self.vmap_k = mode, vmap, vmap_k
        self.self_budget, self.repo_budget = self_budget, repo_budget
        self.self_section = self_section

    def pre_turn(self, ctx) -> str:
        return pre_turn(ctx, self.expander, self.budget_tokens, self.cfg, self.mode,
                        vmap_hint=self.vmap, self_budget=self.self_budget,
                        repo_budget=self.repo_budget, self_section=self.self_section)

    def on_action(self, ctx, command: str, observation: str) -> str | None:
        if not self.vmap:
            return None
        terms = parse_vmap(command)
        if terms is None:
            return None
        t0 = time.time()
        idx = build_index(_get(ctx, "workspace"))
        hits = vmap_search(idx.workspace, terms, self.vmap_k, index=idx)
        notes = _get(ctx, "notes")
        if isinstance(notes, list):
            notes.append({"hook": "vmap", "chain_id": _get(ctx, "chain_id"),
                          "turn": _get(ctx, "turn"), "step": _get(ctx, "step"),
                          "command": command, "terms": terms, "n_shown": len(hits),
                          "seconds": round(time.time() - t0, 3),
                          "shown_qnames": [e.qname for _, e in hits],
                          "shown": [{"qname": e.qname, "origin": e.origin, "score": round(s, 4),
                                     "location": e.location} for s, e in hits]})
        return render_vmap(terms, hits)

    def on_submit(self, ctx):
        return None


def shown_qnames(hook_notes: list[dict]) -> dict[str, list[str]]:
    """qname -> sources that showed it this turn ("map:self", "map:repo", "vmap@<step>").

    Feed it a turn record's ``hook_notes``; combine with the scorer's per-target recall to
    split misses into "never shown", "shown but not read" and "read but not called"."""
    out: dict[str, list[str]] = {}
    for n in hook_notes or []:
        if n.get("hook") == "map":
            for r in n.get("shown", []):
                out.setdefault(r["qname"], []).append(f"map:{r.get('section', r.get('origin'))}")
        elif n.get("hook") == "vmap":
            for q in n.get("shown_qnames", []):
                out.setdefault(q, []).append(f"vmap@{n.get('step')}")
    return out


def map_hooks() -> MapHooks:
    return MapHooks()


def map_hooks_novmap() -> MapHooks:
    h = MapHooks(vmap=False)
    h.name = "map_novmap"
    return h


def map_hooks_full() -> MapHooks:
    h = MapHooks(mode="full", vmap=False)
    h.name = "map_full"
    return h


def map_hooks_random() -> MapHooks:
    h = MapHooks(mode="random", vmap=False)
    h.name = "map_random"
    return h


def map_hooks_selfonly() -> MapHooks:
    h = MapHooks(mode="self_only", vmap=False)
    h.name = "map_selfonly"
    return h


def map_hooks_repoonly() -> MapHooks:
    h = MapHooks(self_section="off")
    h.name = "map_repoonly"
    return h


def map_hooks_v1() -> MapHooks:
    h = MapHooks(mode="v1", vmap=False)
    h.name = "map_v1"
    return h


def map_hooks_expand() -> MapHooks:
    from .expand import LLMExpander
    h = MapHooks(LLMExpander(cache_path=os.environ.get("VERNACULAR_MAP_EXPAND_CACHE") or None))
    h.name = "map_expand"
    return h
