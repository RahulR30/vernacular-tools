"""Agent reuse audit: one static scan of a git repository -> a metrics dict (rendered by `render.py`).

STATIC ONLY. Every operation is a git read (clone --bare, log, ls-tree, cat-file, blame, rev-parse) or
`ast`/`tokenize` parsing of blob text. Nothing from the scanned repository is imported, installed, built or
executed, and no working tree is checked out.

Definitions (all at HEAD unless stated)
- eligible function: a top-level function or method of >= 50 normalized tokens in a non-test .py file
  (tests, fixtures, migrations, vendor, examples, docs, benchmarks and setup.py are excluded; V6 rules).
- clone group: connected component of eligible functions whose token-sequence similarity is >= 0.80
  (V6 calibration: 23/24 hand-checked pairs at >= 0.80 were real copies).
- authorship: `git blame -w` of the function's lines. The function is "agent-written" when most of its lines
  come from commits with an agent identity (author, co-author trailer, "Generated with ..." body, agent branch),
  "human-written" when most come from other commits inside the window, and "older" when most predate the window.
  Blame runs on a deterministic stratified sample of files when a repo is large; estimates are re-weighted.
- reuse miss: an eligible function written in the window whose dominant commit C added it (it did not exist at
  C's parent at that path) while a function with similarity >= 0.80 to it already existed at C's parent.
"""
import collections
import datetime as dt
import hashlib
import os
import random
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor

from . import core

VERSION = "0.1"
GIT_PRE = list(core.GIT_SAFE)


def g(repo, *args, check=True):
    return core.git(repo, *GIT_PRE, *args, check=check)


# ---------------------------------------------------------------- repo resolution
URL_RE = re.compile(r"^(https?://|git@|ssh://|git://|file://)")


def slug_of(url):
    m = re.search(r"github\.com[:/]+([^/\s]+)/([^/\s]+?)(\.git)?/?$", url or "")
    return f"{m.group(1)}/{m.group(2)}" if m else ""


def default_since(today=None):
    t = today or dt.date.today()
    y, m = t.year - 1, t.month
    return dt.date(y, m, 1).isoformat()


def shift_days(iso, days):
    return (dt.date.fromisoformat(iso[:10]) + dt.timedelta(days=days)).isoformat()


def resolve_repo(src, since, cache_dir, log=print):
    """Return (git_dir, name, web_base). Clones a URL into its own new directory (bare, no checkout)."""
    if URL_RE.match(src) or re.match(r"^[\w.-]+/[\w.-]+$", src) and not os.path.exists(src):
        url = src if URL_RE.match(src) else f"https://github.com/{src}.git"
        name = slug_of(url) or re.sub(r"\W+", "_", url)[-60:]
        d = os.path.join(cache_dir, name.replace("/", "__"))
        if not os.path.exists(os.path.join(d, "HEAD")):
            os.makedirs(d, exist_ok=True)
            log(f"cloning {url} (bare, history since {shift_days(since, -31)}, blobs <= 1 MB) ...")
            r = subprocess.run(["git", "clone", "-q", "--bare", "--single-branch",
                                f"--shallow-since={shift_days(since, -31)}", "--filter=blob:limit=1m", url, d],
                               capture_output=True, text=True, env={**os.environ, **core.GIT_ENV})
            if r.returncode != 0:
                raise SystemExit(f"clone failed: {r.stderr.strip()[:400]}")
        repo = d
    else:
        repo = os.path.abspath(src)
        if not os.path.exists(repo):
            raise SystemExit(f"no such path: {src}")
        name = ""
    gd = g(repo, "rev-parse", "--git-dir").strip()
    url = g(repo, "config", "--get", "remote.origin.url", check=False).strip()
    name = name or slug_of(url) or os.path.basename(repo.rstrip("/")).replace("__", "/", 1)
    web = f"https://github.com/{slug_of(url)}" if slug_of(url) else ""
    if not web and re.match(r"^[\w.-]+/[\w.-]+$", name):
        web = f"https://github.com/{name}"
    return repo, name, web


# ---------------------------------------------------------------- blame
def parse_blame(out):
    """porcelain blame -> ({final_line: sha}, {sha: author_time}, boundary_shas)."""
    line_sha, times, boundary = {}, {}, set()
    cur = None
    hdr = re.compile(r"^([0-9a-f]{40}) (\d+) (\d+)")
    for ln in out.splitlines():
        if ln.startswith("\t"):
            continue
        m = hdr.match(ln)
        if m:
            cur = m.group(1)
            line_sha[int(m.group(3))] = cur
        elif cur and ln.startswith("author-time "):
            times[cur] = int(ln.split()[1])
        elif ln == "boundary" and cur:
            boundary.add(cur)
    return line_sha, times, boundary


def blame_file(repo, head, path, ranges):
    args = ["blame", "--porcelain", "-w"]
    for a, b in ranges:
        args += ["-L", f"{a},{b}"]
    r = subprocess.run(["git", *GIT_PRE, "-C", repo, *args, head, "--", path], capture_output=True, text=True,
                       errors="replace", env={**os.environ, **core.GIT_ENV})
    return parse_blame(r.stdout)


def _u(seed, s):
    return int(hashlib.blake2b(f"{seed}|{s}".encode(), digest_size=6).hexdigest(), 16)


# ---------------------------------------------------------------- main audit
def audit_repo(src, since=None, cache_dir=None, exclude=None, blame_member_files=300, blame_other_files=150,
               seed=6, workers=4, name=None, log=print, today=None):
    since = since or default_since(today)
    cache_dir = cache_dir or os.path.join(os.path.expanduser("~"), ".cache", "vernacular", "audit")
    repo, rname, web = resolve_repo(src, since, cache_dir, log=log)
    name = name or rname
    ex_rx = re.compile(exclude) if exclude else None

    def excluded(p):
        return bool(core.TEST_PATH.search(p)) or bool(ex_rx and ex_rx.search(p))

    head = g(repo, "rev-parse", "HEAD").strip()
    head_date = g(repo, "log", "-1", "--format=%cI", head).strip()
    shallow_f = os.path.join(repo, "shallow")
    if not os.path.exists(shallow_f):
        gd = g(repo, "rev-parse", "--git-dir").strip()
        shallow_f = os.path.join(gd if os.path.isabs(gd) else os.path.join(repo, gd), "shallow")
    shallow = set(open(shallow_f).read().split()) if os.path.exists(shallow_f) else set()

    # ---- 1. commits by agent identity (V6 `activity` definition: all commits in window, bots excluded)
    log(f"[{name}] reading commits since {since}")
    allc = core.commits(repo, "1970-01-01", git_fn=g)
    by_sha = {c["sha"]: c for c in allc}
    win = [c for c in allc if c["date"][:10] >= since]
    nonbot = [c for c in win if c["agent"] != "bot"]
    agentc = [c for c in nonbot if c["agent"]]
    fam = collections.Counter(core.agent_family(c["agent"], c["msg"]) for c in agentc)
    monthly = collections.defaultdict(lambda: collections.Counter())
    for c in nonbot:
        monthly[c["date"][:7]]["agent" if c["agent"] else "human"] += 1
    commits_info = dict(total=len(win), bots=len(win) - len(nonbot), nonbot=len(nonbot), agent=len(agentc),
                        agent_share=round(len(agentc) / max(1, len(nonbot)), 4),
                        merges=sum(1 for c in win if len(c["parents"]) > 1),
                        by_agent=dict(fam.most_common()),
                        monthly={m: dict(v) for m, v in sorted(monthly.items())})

    # ---- 2. HEAD function index + clone groups
    log(f"[{name}] indexing functions at {head[:10]}")
    cat = core.Cat(repo, pre=GIT_PRE)
    idx = core.build_index(repo, head, excluded, cat=cat, git_fn=g)
    funcs = idx["funcs"]
    elig = [i for i, f in enumerate(funcs) if f["toks"]]
    edges = core.index_edges(idx, thr=core.GROUP_THR)
    groups = core.components(edges, core.GROUP_THR)
    gid = {}
    for k, grp in enumerate(groups):
        for i in grp:
            gid[i] = k
    nbr = collections.defaultdict(list)
    for i, j, r in edges:
        nbr[i].append((j, r))
        nbr[j].append((i, r))
    log(f"[{name}] {len(elig)} eligible functions, {len(groups)} clone groups, {len(gid)} members")

    # ---- 3. stratified blame sample
    files_all = collections.defaultdict(list)
    for i in elig:
        files_all[funcs[i]["path"]].append(i)
    strat = {"A": sorted(p for p, l in files_all.items() if any(i in gid for i in l)),
             "B": sorted(p for p, l in files_all.items() if not any(i in gid for i in l))}
    caps = {"A": blame_member_files, "B": blame_other_files}
    sampled, weight = {}, {}
    for s, lst in strat.items():
        pick = sorted(lst, key=lambda p: _u(seed, p))[:caps[s]] if len(lst) > caps[s] else lst
        for p in pick:
            sampled[p] = s
        weight[s] = len(lst) / max(1, len(pick))
    log(f"[{name}] blaming {len(sampled)} of {len(files_all)} files "
        f"(members {min(len(strat['A']), caps['A'])}/{len(strat['A'])}, other {min(len(strat['B']), caps['B'])}/{len(strat['B'])})")

    def do_blame(p):
        rng = [(funcs[i]["start"], funcs[i]["end"]) for i in files_all[p]]
        return p, blame_file(repo, head, p, rng)

    attr = {}   # func index -> dict(cls, sha, date, agent_label)
    with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
        for p, (line_sha, times, boundary) in ex.map(do_blame, sorted(sampled)):
            for i in files_all[p]:
                f = funcs[i]
                cls_cnt, sha_cnt = collections.Counter(), collections.Counter()
                for L in range(f["start"], f["end"] + 1):
                    sh = line_sha.get(L)
                    if sh is None:
                        continue
                    c = by_sha.get(sh)
                    if sh in boundary or c is None or c["date"][:10] < since:
                        cls_cnt["older"] += 1
                    else:
                        lab = c["agent"]
                        cls_cnt["agent" if lab and lab != "bot" else "human"] += 1
                        sha_cnt[sh] += 1
                if not cls_cnt:
                    continue
                cls = max(("agent", "human", "older"), key=lambda k: (cls_cnt[k], k == "older"))
                dom = None
                if cls != "older" and sha_cnt:
                    if cls == "agent":
                        cand = [s for s in sha_cnt if by_sha[s]["agent"] and by_sha[s]["agent"] != "bot"]
                    else:
                        cand = [s for s in sha_cnt if not (by_sha[s]["agent"] and by_sha[s]["agent"] != "bot")]
                    dom = max(cand, key=lambda s: (sha_cnt[s], s))
                rec = dict(cls=cls, stratum=sampled[p])
                if dom:
                    c = by_sha[dom]
                    rec.update(sha=dom, date=c["date"][:10], family=core.agent_family(c["agent"], c["msg"]),
                               subject=c["msg"].split("\n", 1)[0][:120])
                attr[i] = rec

    # ---- 4. was each in-window function newly added by its dominant commit? Did a >=0.80 twin already exist?
    log(f"[{name}] checking reuse misses on {sum(1 for a in attr.values() if a.get('sha'))} in-window functions")
    T = core.Trees(repo, pre=GIT_PRE)
    removed_cache = {}

    def removed_in(sh, par):
        """token lists of eligible functions that commit `sh` deleted or moved away (None: too big to check)."""
        if sh not in removed_cache:
            raw = g(repo, "diff-tree", "-r", "-M", "--no-commit-id", "--raw", "--no-abbrev", par, sh, "--", "*.py",
                    check=False)
            lines = [x for x in raw.splitlines() if x.startswith(":")]
            rem = []
            if len(lines) > 150:
                rem = None
            else:
                for line in lines:
                    meta, *paths = line.split("\t")
                    st = meta.split()[-1]
                    if st[0] not in "MRD":
                        continue
                    op, np_ = paths[0], paths[-1]
                    A = T.funcs(par, op)
                    B = T.funcs(sh, np_) if st[0] != "D" else {}
                    rem += [fa["toks"] for q, fa in A.items() if q not in B and len(fa["toks"]) >= core.MIN_TOKENS]
            removed_cache[sh] = rem
        return removed_cache[sh]

    for i, a in attr.items():
        sh = a.get("sha")
        if not sh:
            continue
        c = by_sha[sh]
        if sh in shallow or len(c["parents"]) == 0:
            a["new"] = None
            continue
        a["new"] = funcs[i]["q"] not in T.funcs(c["parents"][0], funcs[i]["path"])
    for i, a in attr.items():
        if not a.get("new"):
            continue
        sh = a["sha"]
        par = by_sha[sh]["parents"][0]
        f = funcs[i]
        at_c = T.funcs(sh, f["path"]).get(f["q"])
        mine = at_c["toks"] if at_c and at_c["toks"] else f["toks"]
        best = None
        same_commit = []
        for j, r in nbr.get(i, ()):
            o = funcs[j]
            prev = T.funcs(par, o["path"]).get(o["q"])
            if prev is None or not prev["toks"]:
                aj = attr.get(j)
                if aj and aj.get("sha") == sh and aj.get("new"):
                    same_commit.append(j)
                continue
            r0 = core.ratio(mine, prev["toks"])
            if r0 >= core.GROUP_THR and (best is None or r0 > best[1]):
                best = (j, round(r0, 3), prev["start"])
        if best or same_commit:
            rem = removed_in(sh, par)
            if rem is None or any(core.ratio(mine, x) >= core.GROUP_THR for x in rem):
                a["new"] = False     # a move or rename (or a sweeping commit we do not try to untangle)
                a["moved"] = True
                continue
        if best:
            a["miss"] = dict(other=best[0], r=best[1], other_line_then=best[2], parent=par)
        if same_commit:
            a["same_commit_copies"] = sorted(same_commit)
    T.close()
    cat.close()

    # ---- 5. aggregate (weighted by stratum sampling fraction)
    def w(i):
        return weight[attr[i]["stratum"]]

    cls_tot, cls_grp = collections.Counter(), collections.Counter()
    for i, a in attr.items():
        cls_tot[a["cls"]] += w(i)
        if i in gid:
            cls_grp[a["cls"]] += w(i)
    members_blamed = [i for i in gid if i in attr]
    mem_cls = collections.Counter(attr[i]["cls"] for i in members_blamed)

    def boot_ratio(cls, B=400):
        """file-cluster bootstrap CI (within strata) of P(in group | cls)."""
        by_file = collections.defaultdict(lambda: [0.0, 0.0])
        for i, a in attr.items():
            if a["cls"] == cls:
                by_file[funcs[i]["path"]][0] += 1
                by_file[funcs[i]["path"]][1] += i in gid
        files = {s: [p for p in by_file if sampled[p] == s] for s in ("A", "B")}
        rng = random.Random(seed)
        vals = []
        for _ in range(B):
            num = den = 0.0
            for s, fl in files.items():
                if not fl:
                    continue
                for _k in range(len(fl)):
                    p = fl[rng.randrange(len(fl))]
                    den += by_file[p][0] * weight[s]
                    num += by_file[p][1] * weight[s]
            if den:
                vals.append(num / den)
        vals.sort()
        if not vals:
            return None
        return [round(vals[int(0.025 * len(vals))], 4), round(vals[min(len(vals) - 1, int(0.975 * len(vals)))], 4)]

    authorship = {}
    for k in ("agent", "human", "older"):
        authorship[k] = dict(functions_est=round(cls_tot[k], 1), in_groups_est=round(cls_grp[k], 1),
                             pct_in_groups=round(100 * cls_grp[k] / cls_tot[k], 2) if cls_tot[k] else None,
                             ci=[round(100 * x, 2) for x in boot_ratio(k)] if cls_tot[k] and boot_ratio(k) else None)
    # reuse misses
    misses = []
    new_by = collections.Counter()
    miss_by = collections.Counter()
    intra = collections.Counter()
    intra_list = []
    monthly_new = collections.defaultdict(collections.Counter)
    for i, a in attr.items():
        if a.get("new"):
            new_by[a["cls"]] += w(i)
            monthly_new[a["date"][:7]]["new_" + a["cls"]] += w(i)
        if a.get("miss"):
            miss_by[a["cls"]] += w(i)
            monthly_new[a["date"][:7]]["miss_" + a["cls"]] += w(i)
            f, o = funcs[i], funcs[a["miss"]["other"]]
            ao = attr.get(a["miss"]["other"], {})
            misses.append(dict(cls=a["cls"], family=a.get("family", ""), path=f["path"], q=f["q"], line=f["start"],
                               end=f["end"], loc=f["end"] - f["start"] + 1, sha=a["sha"], date=a["date"],
                               subject=a.get("subject", ""), weight=round(w(i), 3),
                               other_path=o["path"], other_q=o["q"], other_line=o["start"],
                               other_line_then=a["miss"]["other_line_then"], parent=a["miss"]["parent"],
                               r=a["miss"]["r"], other_cls=ao.get("cls", "unblamed"), group=gid.get(i)))
        if a.get("same_commit_copies") and not a.get("miss"):
            intra[a["cls"]] += w(i)
            intra_list.append((i, a["same_commit_copies"]))
    misses.sort(key=lambda m: (m["cls"] != "agent", -m["loc"], m["path"], m["q"]))

    # groups introduced per month (only groups whose members were all blamed)
    gintro = collections.defaultdict(collections.Counter)
    covered = 0
    for k, grp in enumerate(groups):
        if not all(i in attr for i in grp):
            continue
        covered += 1
        ds = sorted((attr[i].get("date") or "0000", attr[i]["cls"]) for i in grp)
        d2, c2 = ds[1]
        key = "before" if d2 == "0000" else d2[:7]
        gintro[key]["agent" if c2 == "agent" else "human"] += 1

    # top groups by redundant lines
    def loc(i):
        return funcs[i]["end"] - funcs[i]["start"] + 1
    top = []
    for k, grp in enumerate(groups):
        locs = sorted(loc(i) for i in grp)
        top.append((sum(locs) - locs[-1], k))
    top.sort(key=lambda x: (-x[0], x[1]))
    top_groups = []
    for red, k in top[:10]:
        grp = groups[k]
        sims = [r for i in grp for j, r in nbr[i] if j in set(grp) and j > i]
        mem = sorted(grp, key=lambda i: (funcs[i]["path"], funcs[i]["start"]))
        top_groups.append(dict(id=k, size=len(grp), redundant_loc=red, min_sim=min(sims) if sims else None,
                               agent_members=sum(1 for i in grp if attr.get(i, {}).get("cls") == "agent"),
                               blamed_members=sum(1 for i in grp if i in attr),
                               members=[dict(path=funcs[i]["path"], q=funcs[i]["q"], line=funcs[i]["start"],
                                             loc=loc(i), cls=attr.get(i, {}).get("cls", "unblamed"))
                                        for i in mem]))

    agent_miss_loc = sum(m["loc"] * m["weight"] for m in misses if m["cls"] == "agent")
    human_miss_loc = sum(m["loc"] * m["weight"] for m in misses if m["cls"] == "human")
    full = all(weight[s] == 1 for s in weight)

    def rate(k):
        return round(100 * miss_by[k] / new_by[k], 2) if new_by[k] else None

    intra_examples = []
    for i, cps in sorted(intra_list, key=lambda x: (attr[x[0]]["cls"] != "agent", funcs[x[0]]["path"]))[:5]:
        intra_examples.append(dict(path=funcs[i]["path"], q=funcs[i]["q"], line=funcs[i]["start"],
                                   cls=attr[i]["cls"], sha=attr[i]["sha"], family=attr[i].get("family", ""),
                                   copies=[dict(path=funcs[j]["path"], q=funcs[j]["q"], line=funcs[j]["start"])
                                           for j in cps[:3]]))
    res = dict(
        tool=dict(name="vernacular.audit", version=VERSION, static_only=True),
        repo=dict(name=name, web=web, head=head, head_date=head_date, since=since,
                  shallow=bool(shallow), generated=dt.date.today().isoformat() if not today else str(today)),
        commits=commits_info,
        code=dict(files=idx["nfiles"], loc=idx["nloc"], functions=len(funcs), eligible=len(elig),
                  groups=len(groups), members=len(gid),
                  pct_in_groups=round(100 * len(gid) / max(1, len(elig)), 2),
                  groups_per_kloc=round(len(groups) / max(1, idx["nloc"] / 1000), 3),
                  largest_group=max((len(x) for x in groups), default=0)),
        blame=dict(files_blamed=len(sampled), files_total=len(files_all), full_coverage=full,
                   weights={s: round(v, 3) for s, v in weight.items()},
                   functions_blamed=len(attr), members_blamed=len(members_blamed),
                   member_classes=dict(mem_cls)),
        authorship=authorship,
        reuse=dict(new_functions_est={k: round(v, 1) for k, v in new_by.items()},
                   misses_est={k: round(v, 1) for k, v in miss_by.items()},
                   miss_rate_per100_new={k: rate(k) for k in ("agent", "human")},
                   misses_found=dict(collections.Counter(m["cls"] for m in misses)),
                   miss_loc_est=dict(agent=round(agent_miss_loc), human=round(human_miss_loc)),
                   by_family=dict(collections.Counter(m["family"] for m in misses if m["cls"] == "agent")),
                   intra_commit_copies_est={k: round(v, 1) for k, v in intra.items()},
                   intra_examples=intra_examples,
                   list=misses[:200]),
        trend=dict(groups_introduced={m: dict(v) for m, v in sorted(gintro.items())}, groups_covered=covered,
                   monthly={m: {k: round(x, 1) for k, x in v.items()} for m, v in sorted(monthly_new.items())}),
        top_groups=top_groups,
    )
    return res
