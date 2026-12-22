"""Render an audit dict (scan.audit_repo) as self-contained HTML, Markdown and JSON.

The HTML has inline CSS only (light/dark via prefers-color-scheme), no scripts, no external requests.
"""
import html
import json

AGENT_C = ("#257de0", "#338ced")    # categorical slot 1 (blue): agent-written
HUMAN_C = ("#f47230", "#e76624")    # categorical slot 2 (orange): human-written
OLDER_C = ("#b4b4b4", "#5c5c5c")    # neutral: written before the window

DEFAULTS = dict(loc_per_hour=(150, 500), hourly_rate=100)



_ASYNC_SUFFIXES = ("_async", "_sync", "async", "sync")


def _bare(name):
    """Strip sync/async markers from one name part."""
    n = name
    for suf in _ASYNC_SUFFIXES:
        if n.endswith(suf) and len(n) > len(suf):
            n = n[: -len(suf)].rstrip("_")
            break
    if n.startswith("async_"):
        n = n[len("async_"):]
    if n.startswith("Async") and n[5:6].isupper():
        n = n[5:]
    if n.startswith("Sync") and n[4:5].isupper():
        n = n[4:]
    return n


def pattern_of(q, other_q):
    """Name the copy pattern a reuse miss likely follows, or "" when none is recognised.

    "sync/async twin": the two names differ only by a sync/async marker (``afetch`` vs ``fetch``,
    ``AsyncClient.get`` vs ``Client.get``, ``x_sync`` vs ``x``). Such pairs are often deliberate.
    """
    a, b = q.split("#")[0].split("."), other_q.split("#")[0].split(".")
    if len(a) != len(b) or a == b:
        return ""
    ba, bb = [_bare(x) for x in a], [_bare(x) for x in b]
    if ba == bb:
        return "sync/async twin"
    # a leading "a" as the async marker (``acloud_storage_upload`` vs ``cloud_storage_upload``)
    for x, y in ((a, b), (b, a)):
        if x[:-1] == y[:-1] or [_bare(t) for t in x[:-1]] == [_bare(t) for t in y[:-1]]:
            if x[-1].startswith("a") and x[-1][1:] == y[-1]:
                return "sync/async twin"
    return ""


def deliberate_reason(m, rules=()):
    """Why a reuse miss looks deliberate: a path rule the team gave (--deliberate), a sync/async twin, or ""."""
    import re
    for rx in rules or ():
        if re.search(rx, m.get("path", "")) or re.search(rx, m.get("other_path", "")):
            return f"your rule {rx!r}"
    return pattern_of(m["q"], m["other_q"])


def _tag(m, rules=()):
    p = deliberate_reason(m, rules)
    return f" (likely deliberate: {p})" if p else ""


def esc(s):
    return html.escape(str(s), quote=True)


def pct(x, d=1):
    return "n/a" if x is None else f"{x:.{d}f}%"


def blob(r, rev, path, line):
    web = r["repo"]["web"]
    if not web:
        return None
    return f"{web}/blob/{rev}/{path}#L{line}"


def commit_url(r, sha):
    return f"{r['repo']['web']}/commit/{sha}" if r["repo"]["web"] else None


def link(url, text):
    return f'<a href="{esc(url)}">{esc(text)}</a>' if url else esc(text)


def cost(r, loc_per_hour=None, hourly_rate=None):
    lo_h, hi_h = loc_per_hour or DEFAULTS["loc_per_hour"]
    rate = DEFAULTS["hourly_rate"] if hourly_rate is None else hourly_rate
    loc = r["reuse"]["miss_loc_est"].get("agent", 0)
    hrs = (loc / hi_h, loc / lo_h)
    agent_groups = sum(1 for g in r["top_groups"] if g["agent_members"])
    return dict(loc=loc, hours=(round(hrs[0], 1), round(hrs[1], 1)),
                dollars=(round(hrs[0] * rate), round(hrs[1] * rate)), loc_per_hour=(lo_h, hi_h), rate=rate,
                agent_groups_top10=agent_groups)


def summary(r):
    """The four headline numbers, as plain sentences (shared by HTML and Markdown)."""
    c, code, a, ru = r["commits"], r["code"], r["authorship"], r["reuse"]
    fams = ", ".join(f"{k} {v}" for k, v in list(c["by_agent"].items())[:4]) or "none detected"
    am = ru["misses_est"].get("agent", 0)
    return [
        ("Agent share of commits", pct(100 * c["agent_share"]),
         f"{c['agent']:,} of {c['nonbot']:,} non-bot commits since {r['repo']['since']} carry an agent identity "
         f"({fams})."),
        ("Functions in a clone group", pct(code["pct_in_groups"]),
         f"{code['members']:,} of {code['eligible']:,} functions (>= 50 tokens) have a >= 80% similar twin "
         f"elsewhere in the repo; {code['groups']:,} groups, largest {code['largest_group']}."),
        ("Agent-written vs human-written", f"{pct(a['agent']['pct_in_groups'], 0)} vs {pct(a['human']['pct_in_groups'], 0)}",
         "share of functions written in the window that sit in a clone group, by who wrote most of their lines "
         f"(git blame). Written before the window: {pct(a['older']['pct_in_groups'], 0)}."),
        ("Agent reuse misses", f"{am:,.0f}",
         "functions an agent added while a >= 80% similar function already existed at that commit"
         + (f" ({ru['miss_rate_per100_new']['agent']:.1f} per 100 new agent functions; humans: "
            f"{ru['miss_rate_per100_new']['human'] if ru['miss_rate_per100_new']['human'] is not None else 'n/a'})."
            if ru["miss_rate_per100_new"].get("agent") is not None else ".")),
    ]


CSS = """
:root{color-scheme:light;--bg:#ffffff;--panel:#f6f6f4;--ink:#191919;--ink2:#666666;--line:#e2e2de;
--agent:@A0;--human:@H0;--older:@O0;--accent:#1757ac;--code:#efefec}
@media (prefers-color-scheme: dark){:root:not([data-theme="light"]){color-scheme:dark;--bg:#191919;--panel:#222221;
--ink:#efefef;--ink2:#9c9c9c;--line:#383838;--agent:@A1;--human:@H1;--older:@O1;--accent:#84b9f3;--code:#2a2a29}}
:root[data-theme="dark"]{color-scheme:dark;--bg:#191919;--panel:#222221;--ink:#efefef;--ink2:#9c9c9c;--line:#383838;
--agent:@A1;--human:@H1;--older:@O1;--accent:#84b9f3;--code:#2a2a29}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);
font:15px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
main{max-width:1040px;margin:0 auto;padding:28px 16px 64px}
h1{font-size:24px;margin:0 0 4px}h2{font-size:18px;margin:36px 0 8px;padding-top:12px;border-top:1px solid var(--line)}
.sub{color:var(--ink2);margin:0 0 20px}a{color:var(--accent)}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:12px}
.tile{background:var(--panel);border-radius:10px;padding:14px 16px}
.tile .k{color:var(--ink2);font-size:13px}.tile .v{font-size:30px;font-weight:650;margin:2px 0 4px;
font-variant-numeric:tabular-nums}.tile .d{font-size:13px;color:var(--ink2)}
table{border-collapse:collapse;width:100%;font-size:13.5px}th,td{text-align:left;padding:6px 8px;
border-bottom:1px solid var(--line);vertical-align:top}th{color:var(--ink2);font-weight:600}
td.n,th.n{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
.wrap{overflow-x:auto}td.mono,.mono{overflow-wrap:anywhere}.nw{white-space:nowrap}
code,.mono{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12.5px}
.bar{display:flex;height:14px;border-radius:4px;overflow:hidden;gap:2px;background:transparent}
.bar span{display:block;height:100%}.sw{display:inline-block;width:10px;height:10px;border-radius:2px;
margin:0 4px 0 10px;vertical-align:baseline}
.hbar{height:12px;border-radius:0 4px 4px 0;background:var(--agent)}.hbar.h{background:var(--human)}
.hbar.o{background:var(--older)}
.cols{display:flex;align-items:flex-end;gap:3px;height:140px;border-bottom:1px solid var(--line);padding-top:8px}
.col{flex:1;display:flex;flex-direction:column-reverse;gap:2px;min-width:6px}
.col span{display:block;border-radius:0}.col span:last-child{border-radius:4px 4px 0 0}
.xl{display:flex;gap:3px;font-size:11px;color:var(--ink2)}.xl div{flex:1;text-align:center;min-width:6px;overflow:hidden}
.gate{background:var(--code);border-radius:8px;padding:10px 12px;margin:8px 0;white-space:pre-wrap;
font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12.5px}
.note{font-size:13px;color:var(--ink2)}.box{background:var(--panel);border-radius:10px;padding:12px 16px}
details summary{cursor:pointer;color:var(--ink2)}
""".replace("@A0", AGENT_C[0]).replace("@H0", HUMAN_C[0]).replace("@O0", OLDER_C[0]).replace(
    "@A1", AGENT_C[1]).replace("@H1", HUMAN_C[1]).replace("@O1", OLDER_C[1])


def legend():
    return ('<div class="note"><span class="sw" style="background:var(--agent)"></span>agent-written'
            '<span class="sw" style="background:var(--human)"></span>human-written'
            '<span class="sw" style="background:var(--older)"></span>before the window</div>')


def render_html(r, loc_per_hour=None, hourly_rate=None):
    R, c, code, a, ru, tr = r["repo"], r["commits"], r["code"], r["authorship"], r["reuse"], r["trend"]
    head = R["head"]
    out = []
    w = out.append
    w(f"<!doctype html><html lang=en><head><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
      f"<title>Agent Reuse Audit</title><style>{CSS}</style></head><body><main>")
    w(f"<h1>Agent reuse audit: {esc(R['name'])}</h1>")
    w(f"<p class=sub>Commits since {esc(R['since'])} to HEAD {link(commit_url(r, head), head[:10])} "
      f"({esc(R['head_date'][:10])}). Static scan: no code from the repository was run. "
      f"Generated by vernacular.audit {esc(r['tool']['version'])}.</p>")
    w("<div class=tiles>")
    for k, v, d in summary(r):
        w(f"<div class=tile><div class=k>{esc(k)}</div><div class=v>{esc(v)}</div><div class=d>{esc(d)}</div></div>")
    w("</div>")

    # who writes the code
    w("<h2>Who writes the code</h2>")
    tot = max(1, c["nonbot"])
    rows = "".join(
        f"<tr><td>{esc(k)}</td><td class=n>{v:,}</td><td class=n>{100 * v / tot:.1f}%</td>"
        f"<td style='width:45%'><div class=hbar style='width:{min(100, 100 * v / max(c['by_agent'].values()))}%' "
        f"title='{esc(k)}: {v:,} commits'></div></td></tr>" for k, v in c["by_agent"].items())
    w(f"<div class=wrap><table><tr><th>Agent</th><th class=n>Commits</th><th class=n>Share of non-bot commits</th><th></th></tr>"
      f"{rows or '<tr><td colspan=4>No agent identity detected.</td></tr>'}"
      f"<tr><td>Humans (no agent identity)</td><td class=n>{c['nonbot'] - c['agent']:,}</td>"
      f"<td class=n>{100 * (c['nonbot'] - c['agent']) / tot:.1f}%</td><td></td></tr></table></div>")
    if c["monthly"]:
        mx = max(sum(v.values()) for v in c["monthly"].values()) or 1
        w("<p class=note>Commits per month (agent / human):</p><div class=cols>")
        for m, v in c["monthly"].items():
            ag, hu = v.get("agent", 0), v.get("human", 0)
            w(f"<div class=col title='{m}: {ag} agent, {hu} human commits'>"
              f"<span style='height:{140 * ag / mx:.1f}px;background:var(--agent)'></span>"
              f"<span style='height:{140 * hu / mx:.1f}px;background:var(--human)'></span></div>")
        w("</div><div class=xl>" + "".join(f"<div>{m[2:]}</div>" for m in c["monthly"]) + "</div>")
        w('<div class="note"><span class="sw" style="background:var(--agent)"></span>agent commits'
          '<span class="sw" style="background:var(--human)"></span>human commits</div>')

    # duplication by author
    w("<h2>Duplication by author</h2>")
    w(f"<p>{code['members']:,} of {code['eligible']:,} functions ({pct(code['pct_in_groups'])}) are in one of "
      f"{code['groups']:,} clone groups ({code['groups_per_kloc']:.2f} per 1,000 lines of non-test Python).</p>")
    mxp = max([x["pct_in_groups"] or 0 for x in a.values()] + [1])
    rows = ""
    for k, lab, cls in (("agent", "Agent-written in window", ""), ("human", "Human-written in window", " h"),
                        ("older", "Written before the window", " o")):
        x = a[k]
        ci = f"{x['ci'][0]:.0f}–{x['ci'][1]:.0f}%" if x.get("ci") else ""
        rows += (f"<tr><td>{lab}</td><td class=n>{x['functions_est']:,.0f}</td><td class=n>{pct(x['pct_in_groups'])}</td>"
                 f"<td class=n>{ci}</td><td style='width:35%'><div class='hbar{cls}' "
                 f"style='width:{100 * (x['pct_in_groups'] or 0) / mxp:.1f}%' title='{lab}: {pct(x['pct_in_groups'])}'></div></td></tr>")
    w(f"<div class=wrap><table><tr><th>Functions (>= 50 tokens)</th><th class=n>Count (est.)</th><th class=n>In a clone group</th>"
      f"<th class=n>95% CI</th><th></th></tr>{rows}</table></div>")
    b = r["blame"]
    w(f"<p class=note>Authorship = who wrote most of the function's lines (git blame -w at HEAD). Blamed "
      f"{b['files_blamed']:,} of {b['files_total']:,} files"
      + ("" if b["full_coverage"] else " (stratified sample; counts re-weighted, CI from a file bootstrap)") + ".</p>")

    # trend
    w("<h2>New duplication per month</h2>")
    gi = {k: v for k, v in tr["groups_introduced"].items() if k != "before"}
    months = sorted(set(gi) | {m for m in tr["monthly"]})
    months = [m for m in months if m >= R["since"][:7]]
    if months:
        mx = max([sum(gi.get(m, {}).values()) for m in months] + [1])
        w("<p class=note>Clone groups that got their second member that month, by who wrote it:</p><div class=cols>")
        for m in months:
            v = gi.get(m, {})
            ag, hu = v.get("agent", 0), v.get("human", 0)
            w(f"<div class=col title='{m}: {ag} groups introduced by agent code, {hu} by human code'>"
              f"<span style='height:{130 * ag / mx:.1f}px;background:var(--agent)'></span>"
              f"<span style='height:{130 * hu / mx:.1f}px;background:var(--human)'></span></div>")
        w("</div><div class=xl>" + "".join(f"<div>{m[2:]}</div>" for m in months) + "</div>")
        w('<div class="note"><span class="sw" style="background:var(--agent)"></span>introduced by agent code'
          '<span class="sw" style="background:var(--human)"></span>introduced by human code</div>')
        rows = "".join(
            f"<tr><td>{m}</td><td class=n>{gi.get(m, {}).get('agent', 0)}</td><td class=n>{gi.get(m, {}).get('human', 0)}</td>"
            f"<td class=n>{tr['monthly'].get(m, {}).get('new_agent', 0):,.0f}</td>"
            f"<td class=n>{tr['monthly'].get(m, {}).get('miss_agent', 0):,.0f}</td>"
            f"<td class=n>{tr['monthly'].get(m, {}).get('new_human', 0):,.0f}</td>"
            f"<td class=n>{tr['monthly'].get(m, {}).get('miss_human', 0):,.0f}</td></tr>" for m in months)
        w(f"<details><summary>Table view</summary><div class=wrap><table><tr><th>Month</th><th class=n>Groups (agent)</th>"
          f"<th class=n>Groups (human)</th><th class=n>New agent functions</th><th class=n>Agent reuse misses</th>"
          f"<th class=n>New human functions</th><th class=n>Human reuse misses</th></tr>{rows}</table></div></details>")
        w(f"<p class=note>{tr['groups_covered']:,} of {code['groups']:,} groups had every member blamed and are counted here; "
          f"{tr['groups_introduced'].get('before', {}).get('human', 0) + tr['groups_introduced'].get('before', {}).get('agent', 0):,} "
          "of those already existed before the window.</p>")

    # reuse misses
    w("<h2>Agent rewrote it although an equivalent already existed</h2>")
    am = [m for m in ru["list"] if m["cls"] == "agent"]
    rules = r.get("deliberate") or ()
    w(f"<p>{ru['misses_found'].get('agent', 0):,} agent-written functions found"
      + ("" if b["full_coverage"] else f" in the blamed sample (about {ru['misses_est'].get('agent', 0):,.0f} repo-wide)")
      + f"; human-written for comparison: {ru['misses_found'].get('human', 0):,}. Each was added by a commit whose parent "
      "already contained a function with >= 80% token similarity, and was not a move or rename.</p>")
    if am:
        rows = ""
        for m in am[:15]:
            rows += (f"<tr><td class=mono>{link(blob(r, head, m['path'], m['line']), m['path'] + ':' + str(m['line']))}<br>{esc(m['q'])}</td>"
                     f"<td class=nw>{esc(m['family'])}<br><span class=note>{link(commit_url(r, m['sha']), m['sha'][:7])} {esc(m['date'][:7])}</span></td>"
                     f"<td class=mono>{link(blob(r, m['parent'], m['other_path'], m['other_line_then']), m['other_path'] + ':' + str(m['other_line_then']))}"
                     f"<br>{esc(m['other_q'])}"
                     + (f"<br><span class=note>likely deliberate: {esc(deliberate_reason(m, rules))}</span>" if deliberate_reason(m, rules) else "")
                     + f"</td><td class=n>{m['r']:.2f}<br><span class=note>{m['loc']} lines</span></td></tr>")
        w(f"<div class=wrap><table><tr><th>New function (HEAD)</th><th>Written by</th><th>Equivalent that already existed (at the parent commit)</th>"
          f"<th class=n>Similarity</th></tr>{rows}</table></div>")
        if len(am) > 15:
            w(f"<p class=note>{len(am) - 15} more in the JSON report.</p>")
        tw = sum(1 for m in am if pattern_of(m["q"], m["other_q"]))
        tr = sum(1 for m in am if deliberate_reason(m, rules) and not pattern_of(m["q"], m["other_q"]))
        if tw:
            w(f"<p class=note>{tw} of the {len(am)} agent-written misses found look like sync/async twins (names that differ "
              "only by a sync/async marker). Teams often write these on purpose; count them separately if yours does.</p>")
        if tr:
            w(f"<p class=note>{tr} more are in paths you marked as copied on purpose (--deliberate).</p>")

    # top groups
    w("<h2>Largest clone groups</h2><p class=note>Ranked by redundant lines (all members except the largest).</p>")
    rows = ""
    for k, gq in enumerate(r["top_groups"], 1):
        mem = gq["members"]
        shown = "<br>".join(
            f"<span class=mono>{link(blob(r, head, x['path'], x['line']), x['path'] + ':' + str(x['line']))}</span> "
            f"{esc(x['q'])} <span class=note>({esc(x['cls'])})</span>" for x in mem[:4])
        if len(mem) > 4:
            shown += f"<br><span class=note>+{len(mem) - 4} more</span>"
        rows += (f"<tr><td class=n>{k}</td><td class=n>{gq['size']}</td><td class=n>{gq['redundant_loc']:,}</td>"
                 f"<td class=n>{gq['agent_members']}/{gq['blamed_members']}</td><td>{shown}</td></tr>")
    w(f"<div class=wrap><table><tr><th class=n>#</th><th class=n>Members</th><th class=n>Redundant lines</th>"
      f"<th class=n>Agent-written / blamed</th><th>Members (first 4)</th></tr>{rows}</table></div>")

    # cost
    co = cost(r, loc_per_hour, hourly_rate)
    w("<h2>What it costs (an estimate, not a measurement)</h2><div class=box>")
    w(f"<p>Agent reuse misses added about <b>{co['loc']:,} lines</b> that duplicate code the repo already had. "
      f"Reading them in review at {co['loc_per_hour'][0]}–{co['loc_per_hour'][1]} lines per hour is "
      f"<b>{co['hours'][0]:,}–{co['hours'][1]:,} reviewer-hours</b> (about ${co['dollars'][0]:,}–${co['dollars'][1]:,} "
      f"at ${co['rate']}/hour), before any follow-up.</p>")
    w("<p class=note>Assumptions: review speed of 150–500 lines/hour is the commonly cited range for careful code review; "
      "every duplicate line was reviewed once; nothing is counted for later maintenance. Maintenance is the larger, harder to "
      "measure cost: a fix to one copy has to be found and applied to the others. In our V6 study of 21 agent-heavy repos, "
      "about 1 in 10 fix commits touched a clone-group member, and 2.5 per 100 of those (95% CI 0.8–5.5) left a sibling "
      "with the same bug. Change the inputs with --loc-per-hour and --hourly-rate.</p></div>")

    # in-loop
    w("<h2>What Vernacular would have flagged in-loop</h2>")
    w("<p>Vernacular's Gate runs when the agent submits a change, before a human sees it. For the reuse misses above it "
      "would have answered the agent with messages like these, so the agent calls the existing function or says why not:</p>")
    for m in am[:3]:
        w(f"<div class=gate>{esc(m['q'])} ({esc(m['path'])}) duplicates {esc(m['other_q'])} in {esc(m['other_path'])} "
          f"(similarity {m['r']:.2f}). Call it, extend it, or justify the copy.</div>")
    for x in ru.get("intra_examples", [])[:2]:
        cp = x["copies"][0]
        w(f"<div class=gate>This change adds {esc(x['q'])} ({esc(x['path'])}) and a near-identical {esc(cp['q'])} "
          f"({esc(cp['path'])}). Extract one helper.</div>")
    ic = ru["intra_commit_copies_est"]
    w(f"<p class=note>In total: {ru['misses_est'].get('agent', 0):,.0f} agent submits with a reuse miss, plus "
      f"{ic.get('agent', 0):,.0f} agent functions copied within a single change. The text similarity behind these flags was "
      "right on 23 of 24 hand-checked pairs in V6 (96%). Whether each copy should have been a call is a judgement this static "
      "scan cannot make. In a blind re-check of 62 agent reuse misses across 34 public repos (labelled by an AI rater, not yet "
      "human-verified), 56 were full or partial copies, but only 8 (13%) were clear cases where calling the existing function "
      "was right; most were judgement calls such as module boundaries, sync/async twins or per-integration templates.</p>")

    # method
    w("<h2>How this was measured</h2><details><summary>Method and limitations</summary><ul>")
    for li in METHOD:
        w(f"<li>{esc(li)}</li>")
    w("</ul></details></main></body></html>")
    return "".join(out)


METHOD = [
    "Static only: git reads (log, ls-tree, cat-file, blame) and Python's ast/tokenize. Nothing from the repository was "
    "imported, installed, built or executed.",
    "Agent identity: author or committer name/email of a known agent (Copilot, Devin, Claude, Cursor, Codex, Jules, "
    "Gemini, OpenHands and others), a Co-authored-by trailer naming one, a 'Generated with ...' line, or a merge from an "
    "agent branch. Agents used without any trace in git (for example local Cursor or Copilot completions) count as human, "
    "so agent shares are lower bounds.",
    "Functions: top-level functions and methods of at least 50 tokens in non-test Python files (tests, fixtures, "
    "migrations, vendor, examples, docs, benchmarks and setup.py excluded). Docstrings, decorators and the name are "
    "dropped before comparison.",
    "Clone groups: pairs with token-sequence similarity >= 0.80 (difflib ratio on the token stream), found via MinHash "
    "candidates and joined into connected components.",
    "Authorship comes from git blame -w at HEAD and is noisy: reformatting, moves across files and squash merges move "
    "lines to new commits; history before the window is collapsed.",
    "A reuse miss needs: the function was added by its dominant commit, a >= 0.80 similar function existed at that "
    "commit's parent, and no similar function was deleted in the same commit (not a move). It does not prove the "
    "author should have reused the code.",
    "Correlation, not causation: agent-heavy code may be duplicated for reasons other than the agent (generated clients, "
    "connectors, templates).",
]


def render_md(r, loc_per_hour=None, hourly_rate=None):
    R, ru, head = r["repo"], r["reuse"], r["repo"]["head"]
    L = [f"# Agent reuse audit: {R['name']}", "",
         f"Commits since {R['since']} to HEAD `{head[:10]}` ({R['head_date'][:10]}). Static scan; nothing was executed.", ""]
    for k, v, d in summary(r):
        L.append(f"- **{k}: {v}**. {d}")
    L += ["", "## Agents", "", "| Agent | Commits |", "|---|---:|"]
    L += [f"| {k} | {v:,} |" for k, v in r["commits"]["by_agent"].items()]
    L += ["", "## Duplication by author", "", "| Written by | Functions (est.) | In a clone group | 95% CI |",
          "|---|---:|---:|---:|"]
    for k in ("agent", "human", "older"):
        x = r["authorship"][k]
        ci = f"{x['ci'][0]:.0f}–{x['ci'][1]:.0f}%" if x.get("ci") else ""
        L.append(f"| {k} | {x['functions_est']:,.0f} | {pct(x['pct_in_groups'])} | {ci} |")
    L += ["", "## Agent reuse misses (top 15)", "", "| New function | Agent, commit | Existing equivalent | Sim. |",
          "|---|---|---|---:|"]
    for m in [m for m in ru["list"] if m["cls"] == "agent"][:15]:
        u = blob(r, head, m["path"], m["line"])
        o = blob(r, m["parent"], m["other_path"], m["other_line_then"])
        L.append(f"| [{m['path']}:{m['line']}]({u}) `{m['q']}` | {m['family']} {m['sha'][:8]} | "
                 f"[{m['other_path']}:{m['other_line_then']}]({o}) `{m['other_q']}`{_tag(m, r.get('deliberate') or ())} | {m['r']:.2f} |" if u else
                 f"| {m['path']}:{m['line']} `{m['q']}` | {m['family']} {m['sha'][:8]} | "
                 f"{m['other_path']}:{m['other_line_then']} `{m['other_q']}`{_tag(m, r.get('deliberate') or ())} | {m['r']:.2f} |")
    L += ["", "## Largest clone groups", "", "| # | Members | Redundant lines | Agent/blamed | First member |",
          "|---:|---:|---:|---:|---|"]
    for k, gq in enumerate(r["top_groups"], 1):
        x = gq["members"][0]
        L.append(f"| {k} | {gq['size']} | {gq['redundant_loc']:,} | {gq['agent_members']}/{gq['blamed_members']} | "
                 f"{x['path']}:{x['line']} `{x['q']}` |")
    co = cost(r, loc_per_hour, hourly_rate)
    L += ["", "## Cost (estimate)", "",
          f"About {co['loc']:,} duplicate lines from agent reuse misses; at {co['loc_per_hour'][0]}–{co['loc_per_hour'][1]} "
          f"lines/hour that is {co['hours'][0]:,}–{co['hours'][1]:,} reviewer-hours (${co['dollars'][0]:,}–${co['dollars'][1]:,} "
          f"at ${co['rate']}/h). Maintenance (fixes that must reach every copy) is not counted.", "",
          "## Method", ""] + [f"- {x}" for x in METHOD]
    return "\n".join(L) + "\n"


def render_json(r):
    return json.dumps(r, indent=1, sort_keys=False)
