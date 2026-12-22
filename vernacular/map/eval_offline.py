"""Offline Map eval: do each turn's intended targets land in the Map, at what rank/budget?

    .venv/bin/python -m vernacular.map.eval_offline [--tasks tasks] [--repos repos]
        [--budgets 600,1200,2400] [--json out.json] [--chains sns_c01,...]
        [--configs v2,v1,...] [--random-seeds 20] [--expansions exp.json]

Map v2 (W2-05): ``--budgets`` are *repo-section* budgets; the self section has its own
600-token budget. Every config in CONFIGS is scored on the same simulated workspaces and
summarised as a hit-rate table (repo targets in the repo section; self targets in the self
section). The per-target listing is for ``--main`` (default ``v2``). ``v1`` is W1-15's
single list with a shared budget: there the budget is the whole Map.
If ``tasks/split.json`` exists, the table is split by dev/test; otherwise every chain is
reported as dev (and the output says so).

For every ``tasks/<chain>/turn_<k>/`` that has ``intended_targets.json`` (falls
back to ``targets.json``), a simulated turn-k workspace is built in a temp dir:
the pinned library package (symlinked from ``repos/``; tests/ dirs are skipped by
the indexer) plus ``ext/`` holding the *reference* solutions of turns < k at
their ``# path:`` locations (a perfect-agent proxy for the agent's prior code).
The Map is built from that workspace and turn k's requirement.md only -- turn
k's reference/targets are used solely to score the result afterwards.

Missing/partial tasks are reported and skipped, never fatal.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import tempfile
from pathlib import Path

from .adapter import build_map
from .index import build_index
from .render import entry_line
from .retrieve import RankConfig, estimate_tokens, rank

LIB_BY_PREFIX = {"sns": "seaborn", "nx": "networkx"}
ROOT = Path(__file__).resolve().parents[2]


def _turn_no(p: Path) -> int:
    m = re.match(r"turn_(\d+)$", p.name)
    return int(m.group(1)) if m else -1


def load_targets(turn_dir: Path) -> tuple[dict[str, list[str]], str] | None:
    """Return ({'repo': [...], 'self': [...]}, source_file) accepting several shapes."""
    for fname in ("intended_targets.json", "targets.json"):
        p = turn_dir / fname
        if not p.exists():
            continue
        try:
            data = json.loads(p.read_text())
        except Exception:
            continue
        out: dict[str, list[str]] = {"repo": [], "self": []}

        def qn(x):
            if isinstance(x, str):
                return x
            if isinstance(x, dict):
                return x.get("qname") or x.get("name") or x.get("target")
            return None

        if isinstance(data, dict) and "targets" in data and isinstance(data["targets"], (list, dict)):
            data = data["targets"]
        if isinstance(data, dict):
            for k in ("repo", "self"):
                v = data.get(k) or []
                if isinstance(v, dict):  # {qname: why}
                    v = list(v.keys())
                out[k] = [q for q in map(qn, v) if q]
        elif isinstance(data, list):
            for x in data:
                q = qn(x)
                if not q:
                    continue
                origin = (x.get("origin") or x.get("kind") or "") if isinstance(x, dict) else ""
                key = "self" if origin == "self" or q.startswith("ext.") else "repo"
                out[key].append(q)
        if out["repo"] or out["self"]:
            return out, fname
    return None


def lib_for(chain: str, targets: dict[str, list[str]]) -> str | None:
    pre = chain.split("_", 1)[0]
    if pre in LIB_BY_PREFIX:
        return LIB_BY_PREFIX[pre]
    for q in targets.get("repo", []):
        return q.split(".", 1)[0]
    return None


def build_workspace(ws: Path, lib: str, repos: Path, prior_turns: list[Path]) -> list[str]:
    notes: list[str] = []
    src = (repos / lib / lib).resolve()
    if not src.exists():
        raise FileNotFoundError(f"library source {src} missing")
    (ws / lib).symlink_to(src, target_is_directory=True)
    ext = ws / "ext"
    ext.mkdir()
    (ext / "__init__.py").write_text("")
    for td in prior_turns:
        ref = td / "reference.py"
        if not ref.exists():
            notes.append(f"{td.name}: no reference.py")
            continue
        text = ref.read_text()
        m = re.match(r"#\s*path:\s*(\S+)", text.splitlines()[0] if text else "")
        if not m or not m.group(1).startswith("ext/"):
            notes.append(f"{td.name}: bad '# path:' header")
            continue
        dst = ws / m.group(1)
        dst.parent.mkdir(parents=True, exist_ok=True)
        init = dst.parent / "__init__.py"
        if not init.exists():
            init.write_text("")
        dst.write_text(text)
    return notes


# name -> (description, mode, RankConfig factory or None). Weights fixed a priori (see notes).
CONFIGS: dict[str, tuple[str, str, object]] = {
    "v1": ("W1-15 Map: one list, shared budget, v1 ranker", "v1", None),
    "sections": ("two sections, v1 ranker (summary doc, '_' penalty incl. private modules)",
                 "ranked", lambda: RankConfig.v1()),
    "+no_us_pen": ("+ no '_' penalty for module-level functions",
                   "ranked", lambda: RankConfig.v1(private_scope="member")),
    "+fulldoc": ("+ BM25 over the full docstring (param docs etc.)",
                 "ranked", lambda: RankConfig.v1(private_scope="member", doc_mode="full")),
    "+graph": ("+ call-graph neighbours of what ext/ calls (additive)",
               "ranked", lambda: RankConfig.v1(private_scope="member", doc_mode="full",
                                               graph_boost=0.25)),
    "+graph+prf": ("+ PRF on top (= Map v2 as briefed)", "ranked",
                   lambda: RankConfig(graph_boost=0.25)),
    "v2": ("Map v2 default: sections, no module-level '_' penalty, full doc, PRF, no graph",
           "ranked", lambda: RankConfig()),
    "v2-prf": ("v2 without PRF", "ranked", lambda: RankConfig(prf_docs=0)),
    "v2:prf_boosted": ("v2, PRF feedback docs taken after the usage boosts", "ranked",
                       lambda: RankConfig(prf_source="boosted")),
    "v2:graph_mult": ("v2 + multiplicative graph boost (lexically matching neighbours only)",
                      "ranked", lambda: RankConfig(graph_boost=0.25, graph_mode="mult")),
    "v2-fulldoc": ("v2 with summary docstrings", "ranked", lambda: RankConfig(doc_mode="summary")),
    "v2+alldoc": ("v2 with Examples/References kept", "ranked", lambda: RankConfig(doc_mode="full_all")),
    "v2-usage": ("v2 without usage/module boosts (pure retrieval + PRF)", "ranked",
                 lambda: RankConfig(usage_boost=0.0, module_boost=0.0)),
    "full": ("control: unranked full list (public + module-level helpers)", "full", None),
    "full_all": ("control: unranked list of every repo entry", "full_all", None),
    "random": ("control: random repo entries, same budget (mean over seeds)", "random", None),
    "self_only": ("control: self section only", "self_only", None),
}


def eval_turn(turn_dir: Path, chain_dir: Path, repos: Path, budgets: list[int],
              expander=None, configs: list[str] | None = None, main: str = "v2",
              random_seeds: int = 20) -> dict:
    rec: dict = {"chain": chain_dir.name, "turn": _turn_no(turn_dir)}
    got = load_targets(turn_dir)
    if got is None:
        rec["skipped"] = "no usable intended_targets.json / targets.json"
        return rec
    targets, src = got
    rec["targets_source"] = src
    req_p = turn_dir / "requirement.md"
    if not req_p.exists():
        rec["skipped"] = "no requirement.md"
        return rec
    configs = list(configs or CONFIGS)
    if main not in configs:
        configs.insert(0, main)
    lib = lib_for(chain_dir.name, targets)
    prior = sorted((d for d in chain_dir.iterdir() if d.is_dir() and 0 <= _turn_no(d) < rec["turn"]),
                   key=_turn_no)
    tmp = Path(tempfile.mkdtemp(prefix="mapeval_"))
    try:
        rec["notes"] = build_workspace(tmp, lib, repos, prior)
        req = req_p.read_text()
        expansion = ""
        if expander is not None:
            expansion = expander.lookup(req, lib, f"{chain_dir.name}/{turn_dir.name}")
            rec["expansion"] = expansion
            if not expansion:
                rec["notes"].append("no expansion for this turn")
        idx = build_index(tmp)
        by_q = idx.by_qname()
        resolved = {}
        for origin in ("repo", "self"):
            for q in targets[origin]:
                e = by_q.get(q) or _alias(q, by_q)
                resolved[(origin, q)] = e.qname if e else None

        shown: dict[str, dict[int, set[str]]] = {}   # config -> budget -> qnames (or mean hits)
        rand_hits: dict[int, dict[str, float]] = {}
        tokens: dict[str, dict[int, int]] = {}
        main_ranked = None
        for name in configs:
            _, mode, cfgf = CONFIGS[name]
            cfg = cfgf() if cfgf else None
            ranked = None
            if mode == "ranked":
                info: dict = {}
                ranked = rank(idx.entries, req, cfg, expansion, info=info)
                if name == main:
                    main_ranked, rec["prf_terms"] = ranked, info.get("prf_terms", [])
            shown[name], tokens[name] = {}, {}
            if mode == "random":
                for b in budgets:
                    cnt: dict[str, float] = {}
                    toks = 0
                    for sd in range(random_seeds):
                        m = build_map(tmp, req, mode="random", repo_budget=b, seed=sd, index=idx)
                        toks += m.record()["tokens_est"]
                        for q in set(m.selection.qnames):
                            cnt[q] = cnt.get(q, 0.0) + 1.0 / random_seeds
                    rand_hits[b] = cnt
                    shown[name][b] = set(cnt)
                    tokens[name][b] = round(toks / random_seeds)
                continue
            for b in budgets:
                if mode == "v1":
                    m = build_map(tmp, req, b, mode="v1", expansion=expansion, index=idx)
                else:
                    m = build_map(tmp, req, mode=mode, repo_budget=b, cfg=cfg, expansion=expansion,
                                  index=idx, ranked=ranked)
                shown[name][b] = set(m.selection.qnames)
                tokens[name][b] = m.record()["tokens_est"]
                if mode in ("full", "full_all"):   # budget-independent
                    for b2 in budgets:
                        shown[name][b2], tokens[name][b2] = shown[name][b], tokens[name][b]
                    break

        ranks = {e.qname: i + 1 for i, (_, e) in enumerate(main_ranked or [])}
        repo_rank = {}
        for _, e in main_ranked or []:
            if e.origin == "repo":
                repo_rank[e.qname] = len(repo_rank) + 1
        cost = _cumulative_costs(main_ranked or [])
        rows = []
        for origin in ("repo", "self"):
            for q in targets[origin]:
                row = {"target": q, "origin": origin}
                mq = resolved[(origin, q)]
                if mq is None:
                    row["status"] = "not_indexed"
                    rows.append(row)
                    continue
                e = by_q[mq]
                row.update(matched=mq, rank=ranks.get(mq), repo_rank=repo_rank.get(mq),
                           of=len(idx.entries), status="ok",
                           always_shown=e.origin == "self" and not e.is_private,
                           budget_needed=cost.get(mq) if e.origin == "repo" else 0)
                row["hits"] = {}
                for name in configs:
                    if name == "random":
                        row["hits"][name] = {b: rand_hits[b].get(mq, 0.0) for b in budgets}
                    else:
                        row["hits"][name] = {b: float(mq in shown[name][b]) for b in budgets}
                for b in budgets:
                    row[f"in@{b}"] = bool(row["hits"][main][b])
                rows.append(row)
        rec["rows"] = rows
        rec["map_tokens"] = tokens
        rec["n_index"] = len(idx.entries)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return rec


def _alias(q: str, by_q: dict):
    """Resolve a re-exported name (seaborn.desaturate) to its defining entry if unique."""
    tail = "." + q.split(".", 1)[-1].rsplit(".", 1)[-1]
    head = q.split(".", 1)[0] + "."
    cands = [e for k, e in by_q.items() if k.endswith(tail) and k.startswith(head)]
    return cands[0] if len(cands) == 1 else None


def _cumulative_costs(ranked) -> dict[str, int]:
    """Repo-section budget at which each repo entry first fits (greedy fill in rank order,
    no skips, score > 0 only; None = never shown by the ranked mode)."""
    out: dict[str, int] = {}
    run = 0
    for s, e in ranked:
        if e.origin != "repo" or s <= 0:
            continue
        run += estimate_tokens(entry_line(e)) + 1
        out[e.qname] = run
    return out


def load_split(tasks: Path) -> dict[str, str]:
    p = tasks / "split.json"
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text())
    except Exception:
        return {}
    out: dict[str, str] = {}
    if isinstance(data, dict):
        for k, v in data.items():
            if isinstance(v, list):          # {"dev": [...], "test": [...]}
                for c in v:
                    if isinstance(c, str):
                        out[c] = k
            elif isinstance(v, str):         # {"chain": "dev"}
                out[k] = v
    return out


def _fmt(x: float, n: int) -> str:
    return f"{x:.1f}/{n}" if abs(x - round(x)) > 1e-9 else f"{int(round(x))}/{n}"


def summarize(recs: list[dict], budgets: list[int], main: str = "v2",
              split: dict[str, str] | None = None) -> str:
    lines = []
    for r in recs:
        if "skipped" in r:
            lines.append(f"{r['chain']}/turn_{r['turn']}: SKIPPED ({r['skipped']})")
            continue
        for row in r["rows"]:
            if row["status"] != "ok":
                lines.append(f"{r['chain']}/turn_{r['turn']} {row['origin']:4} {row['target']}: NOT INDEXED")
                continue
            hits = " ".join(f"{b}:{'Y' if row[f'in@{b}'] else '.'}" for b in budgets)
            need = f"need~{row['budget_needed']}tok" if row["budget_needed"] is not None else "need=never"
            rr = f" repo-rank {row['repo_rank']}" if row["origin"] == "repo" else ""
            lines.append(f"{r['chain']}/turn_{r['turn']} {row['origin']:4} {row['target']}: "
                         f"rank {row['rank']}/{row['of']}{rr} {need}  [{main}] {hits}")
    lines.append("")
    lines.append(hit_table(recs, budgets, split or {}))
    return "\n".join(lines)


def hit_table(recs: list[dict], budgets: list[int], split: dict[str, str]) -> str:
    """Markdown table: config x (group, budget) target hit counts."""
    ok = [r for r in recs if "skipped" not in r]
    if not ok:
        return "no evaluable turns found"
    configs = list(ok[0]["rows"][0]["hits"]) if ok[0]["rows"] else []
    # groups: per library prefix and all (within each split)
    def grp(r):
        return (split.get(r["chain"], "dev"), r["chain"].split("_", 1)[0])
    groups = sorted({grp(r) for r in ok})
    note = ("" if split else "NOTE: tasks/split.json absent -> every chain is treated as DEV "
            "(nothing here is a held-out result).\n")
    out = [note + f"repo-section budgets {budgets} (est. tokens); self section budget 600; "
           "v1 = shared budget for the whole Map."]
    cols = []
    for sp in sorted({g[0] for g in groups}):
        for lib in sorted({g[1] for g in groups if g[0] == sp}) + ["all"]:
            cols.append((sp, lib))
    hdr = "| config | " + " | ".join(
        f"{sp}:{lib} repo@{b}" for sp, lib in cols for b in budgets) + " | self@" + str(budgets[-1]) \
        + " | tok@" + str(budgets[len(budgets) // 2]) + " |"
    out += [hdr, "|" + "---|" * (hdr.count("|") - 1)]
    for c in configs:
        cells = []
        for sp, lib in cols:
            rows = [row for r in ok for row in r["rows"]
                    if split.get(r["chain"], "dev") == sp and (lib == "all" or r["chain"].startswith(lib + "_"))
                    and row["origin"] == "repo"]
            for b in budgets:
                n = len(rows)
                h = sum(row["hits"][c][b] for row in rows if row["status"] == "ok")
                cells.append(_fmt(h, n))
        srows = [row for r in ok for row in r["rows"] if row["origin"] == "self"]
        sh = sum(row["hits"][c][budgets[-1]] for row in srows if row["status"] == "ok")
        mid = budgets[len(budgets) // 2]
        toks = [r["map_tokens"][c][mid] for r in ok if c in r.get("map_tokens", {})]
        cells.append(_fmt(sh, len(srows)))
        cells.append(str(round(sum(toks) / len(toks))) if toks else "-")
        out.append(f"| {c} | " + " | ".join(cells) + " |")
    return "\n".join(out)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tasks", default=str(ROOT / "tasks"))
    ap.add_argument("--repos", default=str(ROOT / "repos"))
    ap.add_argument("--budgets", default="600,1200,2400", help="repo-section budgets")
    ap.add_argument("--chains", default="", help="comma-separated chain ids (default: all)")
    ap.add_argument("--configs", default="", help=f"subset of {','.join(CONFIGS)} (default: all)")
    ap.add_argument("--main", default="v2", help="config for the per-target listing")
    ap.add_argument("--random-seeds", type=int, default=20)
    ap.add_argument("--json", default="", help="write full records here")
    ap.add_argument("--expansions", default="",
                    help='JSON {"chain/turn_k": "expansion text"} (StaticExpander)')
    a = ap.parse_args(argv)
    budgets = sorted(int(b) for b in a.budgets.split(","))
    tasks, repos = Path(a.tasks), Path(a.repos)
    want = set(filter(None, a.chains.split(",")))
    configs = [c for c in a.configs.split(",") if c] or list(CONFIGS)
    bad = [c for c in configs + [a.main] if c not in CONFIGS]
    if bad:
        ap.error(f"unknown configs {bad}; known: {list(CONFIGS)}")
    expander = None
    if a.expansions:
        from .expand import StaticExpander
        expander = StaticExpander.from_file(a.expansions)
        want = want or {k.split("/")[0] for k in expander.table}
    recs = []
    chains = sorted(d for d in tasks.iterdir() if d.is_dir()) if tasks.exists() else []
    for cd in chains:
        if want and cd.name not in want:
            continue
        for td in sorted((d for d in cd.iterdir() if d.is_dir() and _turn_no(d) >= 0), key=_turn_no):
            try:
                recs.append(eval_turn(td, cd, repos, budgets, expander, configs, a.main,
                                      a.random_seeds))
            except Exception as e:  # robust to half-written tasks
                recs.append({"chain": cd.name, "turn": _turn_no(td),
                             "skipped": f"{type(e).__name__}: {e}"})
    print(summarize(recs, budgets, a.main, load_split(tasks) if tasks.exists() else {}))
    if a.json:
        Path(a.json).write_text(json.dumps(recs, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
