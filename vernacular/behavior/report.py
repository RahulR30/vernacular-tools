"""Render a BehaviorDiff as a PR comment (Markdown) or JSON."""
from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

from vernacular.behavior.core import BehaviorDiff, Row, _Repr


def _fmt(value: Any) -> str:
    if isinstance(value, Decimal):
        return f"{value:.2f}"
    if isinstance(value, float):
        return f"{value:.2f}"
    if isinstance(value, _Repr):
        return value.text
    text = json.dumps(value, default=str) if not isinstance(value, str) else value
    return text if len(text) <= 80 else text[:77] + "..."


def _delta(row: Row) -> str:
    return f"{row.delta:+.2f}" if row.delta is not None else "—"


def _summary(diff: BehaviorDiff, stats: dict) -> str:
    if not diff.changed:
        return (f"No behavior change: all {stats['replayed']:,} replayed inputs "
                f"produce identical output.")
    changed_groups = [g for g, s in stats["groups"].items() if s["changed"]]
    clean_groups = [g for g, s in stats["groups"].items() if not s["changed"]]
    parts = [f"{stats['changed']:,} of {stats['replayed']:,} inputs changed "
             f"({stats['pct_changed']}%)."]
    if len(stats["groups"]) > 1:
        parts.append(f"Changes are in: {', '.join(changed_groups)}.")
        if clean_groups:
            parts.append(f"No change in: {', '.join(clean_groups)}.")
    if stats["avg_delta"] is not None:
        parts.append(f"Average delta {Decimal(stats['avg_delta']):+.2f}, "
                     f"largest {Decimal(stats['max_abs_delta']):.2f}.")
    if stats["error_changes"]:
        parts.append(f"{stats['error_changes']} input(s) changed error behavior.")
    if diff.flagged:
        parts.append(f"**{len(diff.flagged)} flagged row(s) need a human decision "
                     f"before merge.**")
    return " ".join(parts)


def render_markdown(diff: BehaviorDiff, max_rows: int = 50) -> str:
    stats = diff.stats()
    lines = [
        "## Vernacular behavior diff",
        "",
        f"`{diff.function}` · base `{diff.base_label}` → head `{diff.head_label}`",
        "",
        f"**{stats['replayed']:,} replayed · {stats['changed']:,} changed "
        f"({stats['pct_changed']}%) · {stats['unchanged']:,} verified unchanged · "
        f"{stats['flagged']} flagged**",
        "",
        _summary(diff, stats),
        "",
    ]

    if len(stats["groups"]) > 1 or "(ungrouped)" not in stats["groups"]:
        lines += ["| Group | Replayed | Changed | % changed | Avg delta | Max \\|delta\\| |",
                  "|---|---:|---:|---:|---:|---:|"]
        for name, g in stats["groups"].items():
            avg = f"{Decimal(g['avg_delta']):+.2f}" if g["avg_delta"] is not None else "—"
            mx = f"{Decimal(g['max_abs_delta']):.2f}" if g["max_abs_delta"] is not None else "—"
            lines.append(f"| {name} | {g['replayed']:,} | {g['changed']:,} | "
                         f"{g['pct_changed']}% | {avg} | {mx} |")
        lines.append("")

    if diff.flagged:
        lines += ["### ⚠️ Flagged — needs a human decision", ""]
        for r in diff.flagged[:max_rows]:
            where = r.group or f"#{r.index}"
            if r.status == "error-change":
                detail = (f"base: {r.base_error or _fmt(r.base)} → "
                          f"head: {r.head_error or _fmt(r.head)}")
            else:
                detail = f"{_fmt(r.base)} → {_fmt(r.head)} ({_delta(r)})"
            lines.append(f"- **{where}**{f' ({r.label})' if r.label else ''}: {detail} "
                         f"— {'; '.join(r.flags)}")
        if len(diff.flagged) > max_rows:
            lines.append(f"- …and {len(diff.flagged) - max_rows:,} more flagged rows")
        lines.append("")

    if diff.changed:
        shown = diff.changed[:max_rows]
        lines += [f"<details><summary>Changed rows ({len(diff.changed):,}"
                  f"{f', showing {len(shown)}' if len(shown) < len(diff.changed) else ''})"
                  f"</summary>", "",
                  "| # | Group | Label | Before | After | Delta |",
                  "|---:|---|---|---:|---:|---:|"]
        for r in shown:
            before = r.base_error or _fmt(r.base)
            after = r.head_error or _fmt(r.head)
            lines.append(f"| {r.index} | {r.group or ''} | {r.label or ''} | "
                         f"{before} | {after} | {_delta(r)} |")
        lines += ["", "</details>", ""]

    clean = [g for g, s in stats["groups"].items() if not s["changed"]]
    lines += ["### Verified unchanged", "",
              f"{stats['unchanged']:,} of {stats['replayed']:,} inputs produce "
              f"identical output"
              + (f", including every input in: {', '.join(clean)}." if clean
                 and len(stats["groups"]) > 1 else "."),
              "",
              "_Replayed old vs new over the same corpus. "
              "Don't summarize the change, run it._"]
    return "\n".join(lines) + "\n"


def render_json(diff: BehaviorDiff, max_rows: int = 1000) -> str:
    stats = diff.stats()
    payload = {
        **stats,
        "summary": _summary(diff, stats),
        "flagged_rows": [_row(r) for r in diff.flagged[:max_rows]],
        "changed_rows": [_row(r) for r in diff.changed[:max_rows]],
    }
    return json.dumps(payload, indent=2, default=str) + "\n"


def _row(r: Row) -> dict:
    return {
        "index": r.index, "group": r.group, "label": r.label,
        "status": r.status, "input": r.input,
        "base": None if r.base is None else _fmt(r.base),
        "head": None if r.head is None else _fmt(r.head),
        "delta": None if r.delta is None else str(r.delta),
        "base_error": r.base_error, "head_error": r.head_error,
        "flags": r.flags,
    }
