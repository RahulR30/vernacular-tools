"""python -m vernacular.audit <git-url-or-path> [--since DATE] [--out report.html]

Writes report.html plus report.json and report.md next to it. Static only (see vernacular/audit/scan.py).
"""
import argparse
import os
import sys

from . import render, scan


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m vernacular.audit", description=__doc__.split("\n")[0])
    ap.add_argument("src", help="git URL, owner/name (GitHub), or a local repository path (bare or not)")
    ap.add_argument("--since", help="window start YYYY-MM-DD (default: first day of the month one year ago)")
    ap.add_argument("--out", default="report.html", help="HTML path; .json and .md are written next to it")
    ap.add_argument("--name", help="display name (default: from the remote URL)")
    ap.add_argument("--cache", help="clone cache dir for URLs (default ~/.cache/vernacular/audit)")
    ap.add_argument("--exclude", help="extra regex of paths to skip (e.g. generated or vendored code)")
    ap.add_argument("--deliberate", action="append", default=[],
                    help="regex of paths where your team copies on purpose (repeatable); matching pairs are marked "
                         "and counted separately, not hidden")
    ap.add_argument("--blame-files", type=int, default=300, help="max files with clone-group members to blame")
    ap.add_argument("--blame-other", type=int, default=150, help="max other files to blame (baseline rate)")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--seed", type=int, default=6)
    ap.add_argument("--loc-per-hour", default="150-500", help="review speed range for the cost estimate")
    ap.add_argument("--hourly-rate", type=float, default=100)
    ap.add_argument("-q", "--quiet", action="store_true")
    a = ap.parse_args(argv)
    log = (lambda *x: None) if a.quiet else (lambda *x: print(*x, file=sys.stderr))
    res = scan.audit_repo(a.src, since=a.since, cache_dir=a.cache, exclude=a.exclude, blame_member_files=a.blame_files,
                          blame_other_files=a.blame_other, seed=a.seed, workers=a.workers, name=a.name, log=log)
    lo, hi = (int(x) for x in a.loc_per_hour.split("-"))
    res["cost"] = render.cost(res, (lo, hi), a.hourly_rate)
    res["deliberate"] = list(a.deliberate)
    base = os.path.splitext(a.out)[0]
    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    with open(a.out, "w") as f:
        f.write(render.render_html(res, (lo, hi), a.hourly_rate))
    with open(base + ".json", "w") as f:
        f.write(render.render_json(res))
    with open(base + ".md", "w") as f:
        f.write(render.render_md(res, (lo, hi), a.hourly_rate))
    log(f"wrote {a.out}, {base}.json, {base}.md")
    return res


if __name__ == "__main__":
    main()
