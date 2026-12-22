"""Rank index entries against a turn's requirement and fill a token budget.

Default scorer: BM25 (field-weighted, pure Python) over identifier-split
qualified names, docstring text, parameter names and called-names.  Extra
scorers (e.g. embeddings) plug in via ``extra_scorers``; their scores are
min-max normalised and fused linearly with BM25.

Selection policy (``select``):
1. every public ``origin == "self"`` entry (the agent's prior ext/ code) is
   always included, regardless of score (ordered by score);
2. remaining budget is filled greedily with the highest-ranked other entries;
   an entry whose line does not fit is skipped (smaller ones may still fit).
"""
from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Callable, Iterable, Sequence

from .index import Entry

# ---------------------------------------------------------------- tokenising

_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_WORD = re.compile(r"[A-Za-z][A-Za-z0-9]*")

STOPWORDS = frozenset("""
a an the and or of to in on for with by from as at is are be been being it its this that
these those which who whom whose what when where how why if then else than not no nor
into onto over under per via each any all some such only own same so too very can will
just should would could may might must shall do does did done has have had having
we you your our they them their he she his her i me my us
return returns returned value values given use using used function functions
implement implementation module ext py def new write writes should take takes
none true false self cls args kwargs e g ie eg etc also one two
""".split())


def _stem(t: str) -> str:
    # Deliberately light stemming: enough to match palette/palettes, color/colors,
    # normalize/normalized/normalizing; never shorter than 3 chars.
    for suf, rep in (("ies", "y"), ("ing", ""), ("ed", ""), ("es", ""), ("s", "")):
        if t.endswith(suf) and len(t) - len(suf) >= 3:
            if suf == "es" and not t.endswith(("ses", "xes", "zes", "ches", "shes")):
                continue
            if suf == "s" and t.endswith("ss"):
                continue
            return t[: -len(suf)] + rep
    return t


def tokenize(text: str) -> list[str]:
    out: list[str] = []
    for w in _WORD.findall(text.replace("_", " ")):
        for p in _CAMEL.split(w):
            p = p.lower()
            if len(p) < 2 or p in STOPWORDS or p.isdigit():
                continue
            out.append(_stem(p))
    return out


# ---------------------------------------------------------------- BM25F-lite

DEFAULT_FIELD_WEIGHTS = {"name": 3.0, "module": 1.0, "doc": 1.5, "params": 1.0, "calls": 0.5}


# numpydoc sections dropped in doc_mode="full": doctest code and citations are noise for
# matching a natural-language requirement (decided a priori, see W2-05 notes).
NOISY_SECTIONS = ("Examples", "References")
_SECTION_RE = re.compile(r"^\s*([A-Z][A-Za-z ]+)\s*\n\s*-{3,}\s*$", re.M)


def strip_sections(doc: str, drop: Sequence[str] = NOISY_SECTIONS) -> str:
    """Remove numpydoc sections named in ``drop`` (header line + dashes up to the next header)."""
    if not doc:
        return ""
    heads = list(_SECTION_RE.finditer(doc))
    if not heads:
        return doc
    out = [doc[: heads[0].start()]]
    for i, m in enumerate(heads):
        end = heads[i + 1].start() if i + 1 < len(heads) else len(doc)
        if m.group(1).strip() not in drop:
            out.append(doc[m.start(): end])
    return "".join(out)


def doc_text(e: Entry, doc_mode: str = "summary") -> str:
    """summary: docstring up to the first numpydoc section (v1); full: whole docstring
    (parameter docs, Returns, Notes, See Also) minus Examples/References; full_all: everything."""
    if doc_mode == "full":
        return strip_sections(e.doc_full) if e.doc_full else (e.doc_body or e.doc)
    if doc_mode == "full_all":
        return e.doc_full or e.doc_body or e.doc
    return e.doc_body or e.doc


def entry_fields(e: Entry, doc_mode: str = "summary") -> dict[str, list[str]]:
    parts = e.qname.split(".")
    return {
        "name": tokenize(parts[-1]) + (tokenize(parts[-2]) if e.kind == "method" else []),
        "module": tokenize(" ".join(parts[:-1])),
        "doc": tokenize(doc_text(e, doc_mode)),
        "params": tokenize(" ".join(e.params)),
        "calls": tokenize(" ".join(sorted(set(e.body_names)))),
    }


class BM25:
    def __init__(self, entries: Sequence[Entry], field_weights: dict[str, float] | None = None,
                 k1: float = 1.2, b: float = 0.75, doc_mode: str = "summary"):
        self.fw = field_weights or DEFAULT_FIELD_WEIGHTS
        self.k1, self.b = k1, b
        self.tf: list[dict[str, float]] = []
        self.dl: list[float] = []
        df: Counter = Counter()
        for e in entries:
            tf: dict[str, float] = {}
            for f, toks in entry_fields(e, doc_mode).items():
                w = self.fw.get(f, 0.0)
                if not w:
                    continue
                for t in toks:
                    tf[t] = tf.get(t, 0.0) + w
            self.tf.append(tf)
            self.dl.append(sum(tf.values()))
            df.update(tf.keys())
        n = max(len(entries), 1)
        self.n, self.df = n, df
        self.avgdl = (sum(self.dl) / n) or 1.0
        self.idf = {t: math.log(1 + (n - d + 0.5) / (d + 0.5)) for t, d in df.items()}

    def query_weights(self, query_tokens: Iterable[str],
                      extra_weights: dict[str, float] | None = None) -> dict[str, float]:
        q = Counter(query_tokens)
        # Saturate repeated query terms (requirement text repeats key nouns).
        qw = {t: 1.0 + math.log(c) for t, c in q.items() if t in self.idf}
        for t, w in (extra_weights or {}).items():
            if t in self.idf:
                qw[t] = qw.get(t, 0.0) + w
        return qw

    def scores(self, query_tokens: Iterable[str],
               extra_weights: dict[str, float] | None = None,
               qw: dict[str, float] | None = None) -> list[float]:
        if qw is None:
            qw = self.query_weights(query_tokens, extra_weights)
        out = []
        k1, b, avg = self.k1, self.b, self.avgdl
        for tf, dl in zip(self.tf, self.dl):
            s = 0.0
            norm = k1 * (1 - b + b * dl / avg)
            for t, w in qw.items():
                f = tf.get(t)
                if f:
                    s += w * self.idf[t] * f * (k1 + 1) / (f + norm)
            out.append(s)
        return out


# ---------------------------------------------------------------- ranking

ExtraScorer = Callable[[str, Sequence[Entry]], Sequence[float]]


@dataclass
class RankConfig:
    """Ranking knobs. Defaults = Map v2 (W2-05). ``RankConfig.v1()`` = W1-15's ranker.

    v2 values were fixed a priori (textbook RM3 defaults for PRF; boosts on the same scale
    as v1's usage/module boosts). One decision was taken on the eval chains (all dev, no
    split exists): graph_boost defaults to 0 -- see lab/notes/W2-05.md."""
    private_penalty: float = 0.85     # targets are often private helpers: keep mild
    # Which entries get private_penalty: "all" (v1: any '_' part, incl. a private module path),
    # "member" (v2: only classes/methods whose own or class name is private; module-level
    # functions such as seaborn.utils._check_argument are never penalised), "none".
    private_scope: str = "member"
    method_penalty: float = 0.8       # bound methods are harder to reuse than functions
    tiny_penalty: float = 0.7         # loc <= 2 (aliases, trivial getters)
    extra_scorers: list[tuple[float, ExtraScorer]] = field(default_factory=list)
    field_weights: dict[str, float] | None = None
    doc_mode: str = "full"            # "summary" (v1) | "full" | "full_all", see doc_text()
    expansion_weight: float = 1.5     # per-term query weight of expansion terms
    usage_boost: float = 0.5          # x max score, repo entries already called from ext/
    module_boost: float = 0.15        # x max score, siblings in a module ext/ already uses
    # x max score, call-graph neighbours of what ext/ calls. Implemented per the W2-05 brief
    # but OFF by default: on all (dev) chains it displaced 3 targets and added none (notes).
    graph_boost: float = 0.0
    prf_docs: int = 10                # pseudo-relevance feedback: top-k repo docs (0 = off)
    prf_terms: int = 10               # expansion terms taken from them
    prf_weight: float = 0.5           # weight of the strongest PRF term (others scaled)
    # Feedback docs come from the "lexical" first round (BM25 only, textbook RM3) or the
    # "boosted" one (BM25 + usage/module/graph boosts: drifts toward what ext/ already uses).
    prf_source: str = "lexical"
    # "add": neighbours get + graph_boost x max (can lift zero-match entries);
    # "mult": score x (1 + graph_boost x 4) for neighbours that already match lexically.
    graph_mode: str = "add"

    @classmethod
    def v1(cls, **kw) -> "RankConfig":
        base = dict(private_scope="all", doc_mode="summary", graph_boost=0.0, prf_docs=0)
        base.update(kw)
        return cls(**base)


def _minmax(xs: Sequence[float]) -> list[float]:
    if not xs:
        return []
    lo, hi = min(xs), max(xs)
    return [0.0 if hi == lo else (x - lo) / (hi - lo) for x in xs]


def used_by_self(entries: Sequence[Entry]) -> set[str]:
    """qnames of repo entries whose name is called from the agent's ext/ code.

    Name-based (``nx.condensation(...)`` -> any repo entry named ``condensation``);
    private names only match exactly-named private entries. Over-matching common
    names is limited by ignoring names defined > 3 times in the repo."""
    called: set[str] = set()
    for e in entries:
        if e.origin == "self":
            called.update(e.body_names)
    by_name: dict[str, list[Entry]] = {}
    for e in entries:
        if e.origin == "repo" and e.kind != "method":
            by_name.setdefault(e.name, []).append(e)
    out: set[str] = set()
    for n in called:
        cands = by_name.get(n, [])
        if 0 < len(cands) <= 3:
            out.update(c.qname for c in cands)
    return out


def _module_of(e: Entry) -> str:
    return e.file


def _owner(e: Entry) -> str:
    """qname of the class a method belongs to ('' for non-methods)."""
    return e.qname.rsplit(".", 1)[0] if e.kind == "method" else ""


def call_graph(entries: Sequence[Entry]) -> dict[str, set[str]]:
    """Static, name-based repo call graph: qname -> qnames it (probably) calls.

    A called name resolves to same-file definitions when there are any, otherwise to all
    repo definitions of that name if there are at most 3 (common names are dropped)."""
    by_name: dict[str, list[Entry]] = {}
    for e in entries:
        if e.origin == "repo":
            by_name.setdefault(e.name, []).append(e)
    g: dict[str, set[str]] = {}
    for e in entries:
        if e.origin != "repo" or not e.body_names:
            continue
        out: set[str] = set()
        for n in set(e.body_names):
            cands = by_name.get(n, [])
            same = [c for c in cands if c.file == e.file]
            pick = same or (cands if 0 < len(cands) <= 3 else [])
            out.update(c.qname for c in pick if c.qname != e.qname)
        if out:
            g[e.qname] = out
    return g


def graph_neighbours(entries: Sequence[Entry], seeds: set[str]) -> set[str]:
    """1-hop call-graph neighbours (callees and callers) of ``seeds``, plus the methods of
    seed classes (instantiating a class makes its methods relevant). Seeds excluded."""
    if not seeds:
        return set()
    g = call_graph(entries)
    out: set[str] = set()
    for s in seeds:
        out |= g.get(s, set())
    for caller, callees in g.items():
        if callees & seeds:
            out.add(caller)
    seed_classes = {s for s in seeds}
    out.update(e.qname for e in entries if e.kind == "method" and _owner(e) in seed_classes)
    return out - seeds


def prf_weights(bm: BM25, entries: Sequence[Entry], scores: Sequence[float],
                qw: dict[str, float], n_docs: int, n_terms: int, weight: float) -> dict[str, float]:
    """RM3-style pseudo-relevance feedback: the top ``n_docs`` repo entries (score > 0) vote
    for terms by score-weighted length-normalised tf x idf; the best ``n_terms`` terms not
    already in the query (and in at most 10% of entries) are returned with weights scaled so the strongest gets ``weight``."""
    if n_docs <= 0 or n_terms <= 0 or weight <= 0:
        return {}
    top = sorted((i for i, e in enumerate(entries) if e.origin == "repo" and scores[i] > 0),
                 key=lambda i: -scores[i])[:n_docs]
    tot = sum(scores[i] for i in top)
    if not top or tot <= 0:
        return {}
    votes: Counter = Counter()
    for i in top:
        dl = bm.dl[i] or 1.0
        for t, f in bm.tf[i].items():
            # terms in >10% of entries (library/package names, "data") carry no topic
            if t not in qw and bm.df[t] <= 0.1 * bm.n:
                votes[t] += (scores[i] / tot) * (f / dl) * bm.idf[t]
    best = votes.most_common(n_terms)
    if not best:
        return {}
    hi = best[0][1] or 1.0
    return {t: weight * v / hi for t, v in best}


def _penalised_private(e: Entry, scope: str) -> bool:
    if scope == "all":
        return e.is_private
    if scope == "member":
        return e.kind != "function" and e.owner_private
    return False


def rank(entries: Sequence[Entry], requirement: str,
         cfg: RankConfig | None = None, expansion: str = "",
         info: dict | None = None) -> list[tuple[float, Entry]]:
    """Return (score, entry) sorted by descending score (ties by qname).

    ``expansion``: extra query text (e.g. an LLM rewrite of the requirement into the
    library's vocabulary, see expand.py); each of its terms gets ``expansion_weight``.
    ``info``: if a dict is given, diagnostics are written into it (prf terms, seeds, ...)."""
    cfg = cfg or RankConfig()
    if not entries:
        return []
    ext_w = {t: cfg.expansion_weight for t in set(tokenize(expansion))} if expansion else None
    bm25 = BM25(entries, cfg.field_weights, doc_mode=cfg.doc_mode)
    qw = bm25.query_weights(tokenize(requirement), ext_w)

    want_used = cfg.usage_boost or cfg.module_boost or cfg.graph_boost
    used = used_by_self(entries) if want_used else set()
    used_mods = {_module_of(e) for e in entries if e.qname in used}
    neigh = graph_neighbours(entries, used) if (used and cfg.graph_boost) else set()

    def boosted(bm: list[float]) -> list[float]:
        if not used:
            return bm
        top = max(bm) or 1.0
        g_add = cfg.graph_boost * top if cfg.graph_mode == "add" else 0.0
        g_mul = 1.0 + 4 * cfg.graph_boost if cfg.graph_mode == "mult" else 1.0
        return [(s * g_mul if e.qname in neigh else s)
                + (cfg.usage_boost * top if e.qname in used else 0.0)
                + (cfg.module_boost * top if _module_of(e) in used_mods else 0.0)
                + (g_add if e.qname in neigh else 0.0)
                for s, e in zip(bm, entries)]

    lex = bm25.scores((), qw=qw)
    bm = boosted(lex)
    fb = prf_weights(bm25, entries, lex if cfg.prf_source == "lexical" else bm, qw,
                     cfg.prf_docs, cfg.prf_terms, cfg.prf_weight) if cfg.prf_docs else {}
    if fb:
        qw2 = dict(qw)
        for t, w in fb.items():
            qw2[t] = qw2.get(t, 0.0) + w
        bm = boosted(bm25.scores((), qw=qw2))
    if info is not None:
        info.update(prf_terms=sorted(fb, key=lambda t: -fb[t]), used=sorted(used),
                    graph_neighbours=len(neigh), query_terms=len(qw))
    if cfg.extra_scorers:
        fused = [x for x in _minmax(bm)]
        for w, fn in cfg.extra_scorers:
            for i, s in enumerate(_minmax(list(fn(requirement, entries)))):
                fused[i] += w * s
        base = fused
    else:
        base = bm
    out = []
    for s, e in zip(base, entries):
        if _penalised_private(e, cfg.private_scope):
            s *= cfg.private_penalty
        if e.kind == "method":
            s *= cfg.method_penalty
        if e.loc <= 2:
            s *= cfg.tiny_penalty
        out.append((s, e))
    out.sort(key=lambda p: (-p[0], p[1].qname))
    return out


# ---------------------------------------------------------------- budgeted selection

def estimate_tokens(text: str) -> int:
    """~3.5 chars/token for code-ish text; deliberately conservative, no tokenizer dep."""
    return max(1, math.ceil(len(text) / 3.5))


@dataclass
class Selection:
    self_entries: list[tuple[float, Entry]]
    repo_entries: list[tuple[float, Entry]]
    ranks: dict[str, int]         # qname -> 1-based rank among ALL entries (pre-budget)
    tokens: int
    budget: int
    # v2 fields (select_sections); v1 select() leaves the defaults.
    mode: str = "v1"              # v1 | ranked | full | full_all | random | self_only
    self_budget: int = 0
    repo_budget: int = 0
    self_style: str = "full"      # full | compact | names | truncated | off (how ext/ lines render)
    self_tokens: int = 0
    repo_tokens: int = 0
    self_omitted: int = 0         # public ext/ entries not shown (only when style == truncated)
    info: dict = field(default_factory=dict)

    @property
    def qnames(self) -> list[str]:
        return [e.qname for _, e in self.self_entries + self.repo_entries]


def select(entries: Sequence[Entry], requirement: str, budget_tokens: int = 1500,
           line_fn: Callable[[Entry], str] | None = None, cfg: RankConfig | None = None,
           max_skips: int = 50, expansion: str = "") -> Selection:
    from .render import entry_line  # local import to avoid a cycle
    line_fn = line_fn or entry_line
    ranked = rank(entries, requirement, cfg, expansion)
    ranks = {e.qname: i + 1 for i, (_, e) in enumerate(ranked)}

    must = [(s, e) for s, e in ranked if e.origin == "self" and not e.is_private]
    used = sum(estimate_tokens(line_fn(e)) + 1 for _, e in must)
    rest: list[tuple[float, Entry]] = []
    skips = 0
    for s, e in ranked:
        if e.origin == "self" and not e.is_private:
            continue
        if s <= 0:
            break  # no lexical evidence at all: don't pad the prompt with noise
        cost = estimate_tokens(line_fn(e)) + 1
        if used + cost > budget_tokens:
            skips += 1
            if skips > max_skips:
                break
            continue
        rest.append((s, e))
        used += cost
    return Selection(self_entries=must, repo_entries=rest, ranks=ranks,
                     tokens=used, budget=budget_tokens)


# ---------------------------------------------------------------- v2: two sections

MODES = ("ranked", "full", "full_all", "random", "self_only")


def self_pool(entries: Sequence[Entry]) -> list[Entry]:
    """Every public ext/ symbol, in file/line order (unranked)."""
    return sorted((e for e in entries if e.origin == "self" and not e.is_private),
                  key=lambda e: (e.file, e.line))


def full_pool(entries: Sequence[Entry], everything: bool = False) -> list[Entry]:
    """Repo entries for the unranked full-list control, in file/line order.

    Default: the public API (no '_' anywhere in the qname) plus every module-level function,
    private or in a private module (seaborn: 273 entries, ~11k est. tokens). ``everything``:
    all repo entries (seaborn ~30k, networkx ~92k tokens)."""
    out = [e for e in entries if e.origin == "repo"
           and (everything or not e.is_private or e.kind == "function")]
    return sorted(out, key=lambda e: (e.file, e.line))


def fit_self(es: list[Entry], budget: int, line_fn, compact_fn, names_fn) -> tuple[str, int, int]:
    """Choose how to render the self section within ``budget``: full lines, compact lines
    (signature + location, no doc), names grouped by module, or names truncated.
    Returns (style, tokens, n_omitted)."""
    if not es:
        return "full", 0, 0
    for style, fn in (("full", line_fn), ("compact", compact_fn)):
        cost = sum(estimate_tokens(fn(e)) + 1 for e in es)
        if cost <= budget:
            return style, cost, 0
    lines = names_fn(es)
    cost = sum(estimate_tokens(ln) + 1 for ln in lines)
    if cost <= budget:
        return "names", cost, 0
    # Still too big: keep the longest prefix (file order) whose names + a "... and N more"
    # line fit. Linear scan; ext/ rarely has more than a few dozen public symbols.
    for k in range(len(es) - 1, -1, -1):
        lines = names_fn(es[:k]) + [f"... and {len(es) - k} more (ls ext/)"]
        cost = sum(estimate_tokens(ln) + 1 for ln in lines)
        if cost <= budget:
            return "truncated", cost, len(es) - k
    return "truncated", 0, len(es)


def select_sections(entries: Sequence[Entry], requirement: str, *, self_budget: int = 600,
                    repo_budget: int = 1200, cfg: RankConfig | None = None, mode: str = "ranked",
                    expansion: str = "", seed: int = 0, line_fn=None,
                    ranked: list[tuple[float, Entry]] | None = None,
                    max_skips: int = 50) -> Selection:
    """Map v2 selection: two sections with separate budgets.

    * self: every public ext/ symbol, unranked (file order), rendered as compactly as needed
      to fit ``self_budget`` (never ranked out);
    * repo: library entries only, by ``mode``:
      ``ranked`` greedy fill of ``repo_budget`` by rank (score > 0 only);
      ``full``/``full_all`` the unranked full list (control; ignores repo_budget);
      ``random`` a seeded random fill of ``repo_budget`` (control);
      ``self_only`` nothing (interface-memory-like control).
    ``ranked`` may be passed precomputed (offline eval reuses one ranking for many budgets)."""
    import random as _random
    from .render import compact_line, entry_line, names_lines  # local import: avoid a cycle
    if mode not in MODES:
        raise ValueError(f"unknown map mode {mode!r}; expected one of {MODES}")
    line_fn = line_fn or entry_line
    info: dict = {}
    if mode == "ranked" and ranked is None:
        ranked = rank(entries, requirement, cfg, expansion, info=info)
    ranks = {e.qname: i + 1 for i, (_, e) in enumerate(ranked or [])}
    score = {e.qname: s for s, e in (ranked or [])}

    mine = self_pool(entries)
    if self_budget <= 0:   # self section off (e.g. harness --self-listing already lists ext/)
        mine, style, self_tok, omitted = [], "off", 0, 0
    else:
        style, self_tok, omitted = fit_self(mine, self_budget, line_fn, compact_line, names_lines)
    shown_self = mine[: len(mine) - omitted]   # names_lines keeps file order
    self_entries = [(score.get(e.qname, 0.0), e) for e in shown_self]

    repo: list[tuple[float, Entry]] = []
    used = 0
    if mode in ("full", "full_all"):
        for e in full_pool(entries, everything=mode == "full_all"):
            repo.append((0.0, e))
            used += estimate_tokens(line_fn(e)) + 1
    elif mode in ("ranked", "random"):
        if mode == "ranked":
            cands = [(s, e) for s, e in ranked if e.origin == "repo" and s > 0]
        else:
            pool = [e for e in entries if e.origin == "repo"]
            _random.Random(seed).shuffle(pool)
            cands = [(0.0, e) for e in pool]
        skips = 0
        for s, e in cands:
            cost = estimate_tokens(line_fn(e)) + 1
            if used + cost > repo_budget:
                skips += 1
                if skips > max_skips:
                    break
                continue
            repo.append((s, e))
            used += cost
    return Selection(self_entries=self_entries, repo_entries=repo, ranks=ranks,
                     tokens=self_tok + used, budget=self_budget + repo_budget, mode=mode,
                     self_budget=self_budget, repo_budget=repo_budget, self_style=style,
                     self_tokens=self_tok, repo_tokens=used, self_omitted=omitted, info=info)
