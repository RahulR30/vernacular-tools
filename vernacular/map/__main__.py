"""CLI: python -m vernacular.map WORKSPACE REQUIREMENT_MD [--mode ranked] [--json]
       python -m vernacular.map WORKSPACE --vmap "terms"
"""
import argparse
import json
from pathlib import Path

from .adapter import build_map, render_vmap, vmap_search
from .retrieve import MODES

ap = argparse.ArgumentParser(prog="python -m vernacular.map")
ap.add_argument("workspace")
ap.add_argument("requirement", nargs="?", default="-",
                help="path to requirement.md (or '-' for empty)")
ap.add_argument("--mode", default=None, choices=[*MODES, "v1"])
ap.add_argument("--budget", type=int, default=None, help="total cap (v2) / shared budget (v1)")
ap.add_argument("--self-budget", type=int, default=None)
ap.add_argument("--repo-budget", type=int, default=None)
ap.add_argument("--vmap", default=None, help="run a vmap query instead of building the Map")
ap.add_argument("--json", action="store_true", help="print the selection record instead")
a = ap.parse_args()
if a.vmap is not None:
    print(render_vmap(a.vmap, vmap_search(a.workspace, a.vmap)))
    raise SystemExit(0)
req = "" if a.requirement == "-" else Path(a.requirement).read_text(encoding="utf-8")
res = build_map(a.workspace, req, a.budget, mode=a.mode, self_budget=a.self_budget,
                repo_budget=a.repo_budget, vmap_hint=True)
print(json.dumps(res.record(), indent=1) if a.json else res.text, end="")
if not a.json:
    r = res.record()
    print(f"\n[{r['n_index']} indexed, {r['n_shown']} shown, ~{r['tokens_est']} tok, "
          f"prf={r['prf_terms']}, {res.seconds:.2f}s]")
