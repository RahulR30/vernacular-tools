"""Gate detector entry point: ``detect(before_ws, after_ws, candidates=None)``.

Called by ``vernacular/gate/hook.py`` (W1-14) on every submit.  For each agent
function ``g`` written/changed this turn (``candidates``, qualified names in
``after_ws``):

  1. retrieve the top-k existing repo functions plus the top-``self_k`` of the
     agent's own earlier ``ext`` functions from the turn-start snapshot
     ``before_ws`` with W1-13's ``GateIndex`` (lexical + AST + signature, no
     callee features);
  2. drop pairs whose arities cannot line up;
  3. run the behavioral checker (``equiv.check_many``) on all surviving pairs in
     ONE sandbox subprocess (temp cwd, Agg backend, wall budget);
  4. return a ``Duplicate`` for each ``equivalent`` verdict.

No callee overlap anywhere (SPEC methodology rule 1).

v2 (W2-13): g and f may be methods or callable objects (``C.__call__``), bound to
instances built from harvested/default/synthesized constructor args.  f gets real
inputs from the offline library pools (lab/proto/W2-13/data, harvested from the
pinned library's doctests + upstream test suite) and from a turn-start harvest of the
agent's own ext code (:func:`prepare`; imports ext, runs ext doctests, drives ext
functions and records the args reaching other ext functions -- never any test file,
never tasks/).  Checks run in children forked from a warm server
(``equiv.warm_up``), so libraries are imported once per workspace, not per submit.

Loading: g and f are imported from ``after_ws`` (one interpreter cannot import
two ``ext`` packages).  If f's source changed or vanished since turn start, f is
exec'd from its turn-start file text instead (relative imports resolve against
``after_ws``).  The snapshot itself is never put on ``sys.path``.

Budget: total wall time <= ``budget_s`` (default 50 s; lead asks <= ~60 s per
submit).  Pairs are ordered round-robin by retrieval rank so every g gets its
best candidate checked first; unfinished pairs are simply not reported.
"""
from __future__ import annotations

import ast
import os
import threading
import time
from pathlib import Path

from vernacular.gate import equiv
from vernacular.gate import inputs as inp
from vernacular.gate import textsim
from vernacular.gate.index import (GateIndex, changed_functions, iter_workspace_files,
                                   records_from_source)

DEFAULT_K = 5
_INDEX_CACHE: dict[tuple, GateIndex] = {}
last_log: dict = {}   # diagnostics of the most recent call (for debugging / lab notes)


def _ws_key(ws: Path) -> tuple:
    sig = []
    for p, mod in iter_workspace_files(ws):
        try:
            st = p.stat()
            sig.append((mod, st.st_mtime_ns, st.st_size))
        except OSError:
            pass
    return (str(ws.resolve()), tuple(sig))


def _before_index(before_ws: Path) -> GateIndex:
    key = _ws_key(before_ws)
    idx = _INDEX_CACHE.get(key)
    if idx is None:
        _INDEX_CACHE.clear()
        idx = _INDEX_CACHE[key] = GateIndex.build(before_ws)
    return idx


def _module_file(ws: Path, module: str) -> Path | None:
    base = ws.joinpath(*module.split("."))
    for p in (base.with_suffix(".py"), base / "__init__.py"):
        if p.is_file():
            return p
    return None


def _records_for(ws: Path, qnames: list[str]) -> dict:
    """qname -> FuncRecord for module-level functions among ``qnames`` in ``ws``."""
    by_mod: dict[str, list[str]] = {}
    for q in qnames:
        mod, _, _ = q.rpartition(".")
        by_mod.setdefault(mod, []).append(q)
        # a method qname a.b.C.m has module a.b; try that too
        mod2 = mod.rpartition(".")[0]
        if mod2:
            by_mod.setdefault(mod2, []).append(q)
    out = {}
    for mod, qs in by_mod.items():
        p = _module_file(ws, mod)
        if p is None:
            continue
        try:
            recs = records_from_source(p.read_text(encoding="utf-8"), mod, str(p), origin="self",
                                       include_stubs=True)
        except (SyntaxError, UnicodeDecodeError, ValueError):
            continue
        for r in recs:
            if r.qname in qs:
                out[r.qname] = r
    return out


def _arity(src: str, is_method: bool = False) -> tuple[int, int, bool]:
    """(n_required, n_total, has_var) of the first def in ``src`` (``self`` not counted
    for methods)."""
    try:
        fn = next(n for n in ast.walk(ast.parse(src))
                  if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)))
    except (StopIteration, SyntaxError, ValueError):
        return 0, 0, True
    a = fn.args
    pos = a.posonlyargs + a.args
    if is_method and pos and pos[0].arg in ("self", "cls"):
        pos = pos[1:]
    n_req = len(pos) - len(a.defaults) + sum(1 for d in a.kw_defaults if d is None)
    n_tot = len(pos) + len(a.kwonlyargs)
    return n_req, n_tot, bool(a.vararg or a.kwarg)


def _compatible(g, f) -> bool:
    g_req, g_tot, g_var = _arity(g.source, g.is_method)
    f_req, f_tot, f_var = _arity(f.source, f.is_method)
    return (g_req <= f_tot or f_var) and (f_req <= g_tot or g_var)


def _f_ref(f_rec, before_ws: Path, after_ws: Path, after_recs: dict) -> equiv.FuncRef:
    a = after_recs.get(f_rec.qname)
    if a is not None and a.body_hash == f_rec.body_hash:
        return equiv.FuncRef(qname=f_rec.qname, sys_path=[str(after_ws)])
    mod = f_rec.qname.rpartition(".")[0]
    if f_rec.is_method:
        mod = mod.rpartition(".")[0]
    p = _module_file(before_ws, mod)
    src = p.read_text(encoding="utf-8") if p else f_rec.source
    is_pkg = p is not None and p.name == "__init__.py"
    return equiv.FuncRef(source=src, name=f_rec.qname[len(mod) + 1:],
                         module="_vern_before_" + mod.replace(".", "_"),
                         sys_path=[str(after_ws)], pool_key=f_rec.qname,
                         package=mod if is_pkg else mod.rpartition(".")[0])


def _score(v: equiv.Verdict) -> float:
    # confidence grows with the number of non-trivial agreements; 1.0 never reached
    return round(v.agreement_rate * (1 - 1 / (1 + v.n_agree_nontrivial)), 4)


_SELF_POOLS: dict[tuple, dict] = {}     # turn-start harvest, keyed by the snapshot signature
_SELF_THREADS: dict[tuple, threading.Thread] = {}


def _has_ext_functions(ws: Path) -> bool:
    for p, mod in iter_workspace_files(ws):
        from vernacular.gate.runtime import is_self_module
        if is_self_module(mod):
            try:
                if "def " in p.read_text(encoding="utf-8", errors="replace"):
                    return True
            except OSError:
                pass
    return False


def _harvest_self(before_ws: Path, key: tuple, timeout: float) -> None:
    pools: dict = {}
    if _has_ext_functions(before_ws):
        diag: list = []
        try:
            pools = inp.harvest_self(str(before_ws), timeout=timeout, diag=diag)
        except Exception as e:  # noqa: BLE001 - harvesting is best effort
            diag.append(f"{type(e).__name__}: {e}")
        pools["__diag__"] = diag[-3:]
    _SELF_POOLS[key] = pools


def prepare(before_ws, timeout: float = 15.0, background: bool = True, after_ws=None):
    """Start the turn-start harvest of the agent's own ext/ functions (see
    :func:`inputs.harvest_self`).  Call at turn start (e.g. from ``Gate.__init__``) so the
    first submit does not pay for it; ``detect`` calls it lazily otherwise.  Idempotent
    per snapshot content.  With ``after_ws`` (the live workspace) it also starts the
    warm fork server that ``equiv.check_many`` uses."""
    before_ws = Path(before_ws)
    if after_ws is not None:
        equiv.warm_up([str(Path(after_ws))])
    key = _ws_key(before_ws)
    if key in _SELF_POOLS or key in _SELF_THREADS:
        return key
    if background:
        t = threading.Thread(target=_harvest_self, args=(before_ws, key, timeout), daemon=True)
        _SELF_THREADS[key] = t
        t.start()
    else:
        _harvest_self(before_ws, key, timeout)
    return key


def _self_pools(before_ws: Path, wait_s: float) -> dict:
    key = prepare(before_ws, timeout=wait_s, background=True)
    t = _SELF_THREADS.get(key)
    if t is not None:
        t.join(wait_s + 5)
        _SELF_THREADS.pop(key, None)
    if len(_SELF_POOLS) > 8:
        for k in list(_SELF_POOLS)[:-4]:
            if k != key:
                _SELF_POOLS.pop(k, None)
    return _SELF_POOLS.get(key, {})


def _eligible(rec) -> bool:
    """Functions, methods and callable objects (``C.__call__``); other dunders are not
    behavioral targets."""
    if rec.name.startswith("__") and rec.name.endswith("__"):
        return rec.is_method and rec.name == "__call__"
    return True


# G2 confidence tiers (lab/notes/G2.md). A behavioural match is only *advisory* (logged, never
# blocks) when the evidence is of a kind that was mostly false on human-written new code:
ALT_IMPL_TEXT = 0.55        # ...two large functions (>= ALT_IMPL_TOKENS) with this little shared
ALT_IMPL_TOKENS = 150       #    structure: an alternative algorithm agreeing on small probe inputs
PASSTHROUGH_FRAC = 0.5      # ...f just returned its own argument on >= this share of agreements
# A text near-clone (V6 normalized tokens) of a retrieved f rejects even when probes could not
# decide (plotting, mutation, opaque outputs) -- but never when the probes found a counterexample.
TEXT_CLONE = 0.90
TEXT_MIN_TOKENS = 50


# Behaviour alone (probe outputs agree, but the code shares little structure) blocks only when the
# agreement is strong: many distinct outputs on many non-trivial inputs, exact (not a narrower domain
# or a pinned specialisation). Otherwise it is advisory -- on the G2 negative set most behaviour-only
# matches were alternative algorithms or functions that coincide on small probe inputs.
BEHAVIOUR_TEXT = 0.70       # text ratio at/above which text and behaviour "both agree"
STRONG_DISTINCT = 20        # behaviour-only blocks with >= this many distinct agreeing outputs...
STRONG_NONTRIVIAL = 20      # ...on >= this many non-trivial inputs, and relation == ""
CALLEE_TEXT = 0.85          # same-shaped wrappers (text >= this) that call different implementations
SMALL_TOKENS = 40           # ...or a small helper (<= this many tokens: a mean, a range) re-implemented,
SMALL_DISTINCT = 3          #    on non-boolean outputs (>= this many distinct; predicates coincide easily)


def _free_refs(src: str) -> set[str] | None:
    """External names ``src`` refers to: free (non-local, non-builtin) names with their attribute
    chain (``nx.foo``, ``_impl``), and ``self.<attr>`` chains."""
    import builtins
    import textwrap
    try:
        fn = next(n for n in ast.walk(ast.parse(textwrap.dedent(src)))
                  if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)))
    except (SyntaxError, StopIteration, ValueError):
        return None
    a = fn.args
    local = {p.arg for p in a.posonlyargs + a.args + a.kwonlyargs}
    local |= {x.arg for x in (a.vararg, a.kwarg) if x}
    for n in ast.walk(fn):
        if isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del)):
            local.add(n.id)
        elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n is not fn:
            local.add(n.name)
        elif isinstance(n, ast.alias):
            local.add((n.asname or n.name).split(".")[0])
        elif isinstance(n, ast.arg):
            local.add(n.arg)
    local -= {"self", "cls"}
    out = set()
    parents = {c: p for p in ast.walk(fn) for c in ast.iter_child_nodes(p)}
    for n in ast.walk(fn):
        if not (isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)) or n.id in local:
            continue
        if n.id == fn.name or (hasattr(builtins, n.id) and n.id not in ("self", "cls")):
            continue
        parts, x = [n.id], n
        while isinstance(parents.get(x), ast.Attribute):
            x = parents[x]
            parts.append(x.attr)
        if n.id in ("self", "cls") and len(parts) == 1:
            continue
        out.add(".".join(parts[:2] if n.id in ("self", "cls") else parts))
    return out


def calls_other_impl(g_src: str, f_src: str) -> bool:
    """g and f each refer to an external function / attribute the other does not: same-shaped
    wrappers around different implementations (edmonds_karp vs preflow_push, Norm vs Perc)."""
    cg, cf = _free_refs(g_src), _free_refs(f_src)
    return bool(cg is not None and cf is not None and (cg - cf) and (cf - cg))


def tier_of(v: "equiv.Verdict", g_src: str, f_src: str) -> tuple[str, list[str], float]:
    """("reject" | "advise", reasons, text ratio) for an equivalent verdict."""
    tr = textsim.ratio(g_src, f_src)
    why = []
    n_tok = max(len(textsim.tokens(g_src)), len(textsim.tokens(f_src)))
    if tr < ALT_IMPL_TEXT and n_tok >= ALT_IMPL_TOKENS:
        why.append("alt_impl")
    if v.n_passthrough and v.n_passthrough >= PASSTHROUGH_FRAC * max(1, v.n_agree_ok):
        why.append("passthrough")
    if why and tr >= TEXT_CLONE and min(len(textsim.tokens(g_src)), len(textsim.tokens(f_src))) >= TEXT_MIN_TOKENS:
        why = []        # text and behaviour both agree: a near-verbatim copy blocks even on pass-through probes
    if tr < BEHAVIOUR_TEXT and not why:
        n_min = min(len(textsim.tokens(g_src)), len(textsim.tokens(f_src)))
        strong = (v.n_distinct_outputs >= STRONG_DISTINCT and v.n_agree_nontrivial >= STRONG_NONTRIVIAL
                  and not v.relation)
        small = n_min <= SMALL_TOKENS and v.n_distinct_outputs >= SMALL_DISTINCT
        if not (strong or small):
            why.append("behaviour_only")
    if tr >= CALLEE_TEXT and calls_other_impl(g_src, f_src):
        why.append("calls_other_impl")
    return ("advise" if why else "reject"), why, round(tr, 3)


def detect(before_ws, after_ws, candidates: list[str] | None = None, *, k: int = DEFAULT_K,
           self_k: int = 5, method_k: int = 2,
           budget_s: float = 50.0, per_pair_s: float = 6.0, max_inputs: int = 30,
           self_harvest_s: float = 12.0, use_pools: bool = True, tiers: bool = True,
           text_clone: float | None = TEXT_CLONE):
    """Return ``hook.Duplicate`` claims for agent functions that behave like existing ones.

    g and f may be module-level functions, methods or callable objects (``C.__call__``);
    a method is checked on instances built from harvested / default / synthesized
    constructor arguments.  At most ``method_k`` repo methods per g (constructing
    library objects is costly and usually needs state).  f gets real inputs from the
    offline library pools and from the turn-start harvest of the agent's own code."""
    from vernacular.gate.hook import Duplicate  # lazy: hook imports us lazily too

    t0 = time.monotonic()
    # resolve(): the sandboxed probes run with a different cwd, so relative workspace paths made every
    # pair fail to import and come back 'inconclusive' -> silently zero duplicates.
    before_ws, after_ws = Path(before_ws).resolve(), Path(after_ws).resolve()
    log: dict = {"pairs": [], "skipped": []}
    last_log.clear()
    last_log.update(log)
    equiv.warm_up([str(after_ws)])      # warm fork server imports libraries while we retrieve
    idx = _before_index(before_ws)
    if candidates is None:
        candidates = [r.qname for r in changed_functions(after_ws, idx)]
    cand_set = set(candidates)
    g_recs = _records_for(after_ws, list(candidates))

    per_g: list[list[tuple]] = []
    for gq in candidates:
        g = g_recs.get(gq)
        if g is None or not _eligible(g):
            log["skipped"].append({"g": gq, "why": "dunder" if g else "not found"})
            continue
        # top-k repo functions + top-self_k of the agent's own earlier functions: ext/
        # is small and self-reuse is where agents fail most, so it gets its own quota
        # instead of competing with ~700 library functions for k slots.
        rows, n_repo, n_self, n_meth = [], 0, 0, 0
        for hit in idx.query(g, k=len(idx.records), exclude=cand_set):
            f = hit.record
            if f.qname in cand_set or not _eligible(f):
                continue
            is_self = f.origin == "self"
            if (n_self >= self_k) if is_self else (n_repo >= k):
                continue
            if f.is_method and not is_self and n_meth >= method_k:
                continue
            if not _compatible(g, f):
                continue
            rows.append((g, f, hit))
            n_self += is_self
            n_repo += not is_self
            n_meth += f.is_method and not is_self
            if n_repo >= k and n_self >= self_k:
                break
        # a near-verbatim text match is checked first: it decides g (text_clone) even if later,
        # slower candidates time out
        rows.sort(key=lambda r: -(textsim.ratio(r[0].source, r[1].source) >= TEXT_CLONE))
        per_g.append(rows)
    # round-robin by rank so each g's best candidate is checked first
    width = max((len(r) for r in per_g), default=0)
    order = [row for tier in zip(*[r + [None] * (width - len(r)) for r in per_g]) for row in tier if row]
    if not order:
        log["latency_s"] = round(time.monotonic() - t0, 3)
        last_log.update(log)
        return []
    pools: dict = {}
    if use_pools and any(f.origin == "self" for _, f, _ in order):
        t1 = time.monotonic()
        pools = dict(_self_pools(before_ws, min(self_harvest_s, budget_s * 0.3)))
        log["self_harvest"] = {"s": round(time.monotonic() - t1, 2),
                               "n": {q: len(v) for q, v in pools.items() if q != "__diag__"},
                               "diag": pools.pop("__diag__", [])}
    after_recs = _records_for(after_ws, [f.qname for _, f, _ in order])
    pairs = [(equiv.FuncRef(qname=g.qname, sys_path=[str(after_ws)]),
              _f_ref(f, before_ws, after_ws, after_recs)) for g, f, _ in order]
    remaining = max(5.0, budget_s - (time.monotonic() - t0))
    verdicts = equiv.check_many(pairs, timeout=remaining, per_pair_s=per_pair_s,
                                sys_path=[str(after_ws)], max_inputs=max_inputs,
                                pools=pools, use_pools=use_pools)
    out = []
    for (g, f, hit), v in zip(order, verdicts):
        tier, why, tr = tier_of(v, g.source, f.source) if tiers else ("reject", [], None)
        log["pairs"].append({"g": g.qname, "f": f.qname, "status": v.status,
                             "relation": v.relation, "agree": f"{v.n_agree}/{v.n_inputs}",
                             "sources": v.sources, "notes": v.notes, "text": tr})
        if v.status != equiv.EQUIVALENT:
            if (text_clone is not None and v.status == equiv.INCONCLUSIVE and tr is not None
                    and tr >= text_clone
                    and min(len(textsim.tokens(g.source)), len(textsim.tokens(f.source))) >= TEXT_MIN_TOKENS
                    and not calls_other_impl(g.source, f.source)):
                # probes could not decide; the code is a near-copy -> reject on text
                out.append(Duplicate(g.qname, f.qname, {
                    "method": "text_clone", "score": round(0.5 * tr, 4), "text": tr, "tier": "reject",
                    "retrieval_score": round(hit.score, 5), "verdict": v.summary()[:300]}))
            continue
        ev = {"method": "retrieval+behavior", "score": _score(v), "n_agree": v.n_agree,
              "n_total": v.n_inputs, "n_inputs": v.n_inputs,
              "n_agree_nontrivial": v.n_agree_nontrivial, "mapping": v.mapping,
              "retrieval_score": round(hit.score, 5), "verdict": v.summary()[:300]}
        if v.relation:
            ev["relation"] = v.relation          # "specialization" | "narrower_domain"
        if v.fixed:
            ev["fixed"] = {k_: equiv._short(x, 40) for k_, x in v.fixed.items()}
        if v.domain_gap:
            ev["domain_gap"] = dict(v.domain_gap)
        if v.construction:
            ev["construction"] = v.construction
        if v.example:
            ev["example"] = dict(v.example)
        if tiers:
            ev.update(tier=tier, text=tr, n_passthrough=v.n_passthrough)
            if why:
                ev["tier_reasons"] = why
        out.append(Duplicate(g.qname, f.qname, ev))
    log["latency_s"] = round(time.monotonic() - t0, 3)
    last_log.update(log)
    return out
