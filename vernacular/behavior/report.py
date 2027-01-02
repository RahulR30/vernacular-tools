"""Render a BehaviorDiff as a PR comment (Markdown) or JSON."""
from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

from vernacular.behavior.core import UNGROUPED, BehaviorDiff, Row, _Repr, as_decimal


def _money(value: Decimal, sign: str = "") -> str:
    cents = f"{value:{sign}.2f}"
    return cents if value.is_finite() and Decimal(cents) == value else f"{value:{sign}}"


def _average(value: str, sign: str = "") -> str:
    number = Decimal(value)
    return f"{number:{sign}.2g}" if 0 < abs(number) < Decimal("0.01") else f"{number:{sign}.2f}"


def _fmt(value: Any) -> str:
    number = as_decimal(value)
    if number is not None and not isinstance(value, int):
        return _money(number)
    text = json.dumps(value, default=str) if not isinstance(value, (str, _Repr)) else str(value)
    return text if len(text) <= 80 else text[:77] + "..."


def _delta(row: Row) -> str:
    return _money(row.delta, "+") if row.delta is not None else "—"


def _cell(text: Any, limit: int | None = 200) -> str:
    text = " ".join(str(text).split())
    for char, safe in (("&", "&amp;"), ("<", "&lt;"), ("|", "\\|")):
        text = text.replace(char, safe)
    return text if limit is None or len(text) <= limit else text[:limit - 3] + "..."


def _verified_groups(stats: dict) -> list[str]:
    return [g for g, s in stats["groups"].items() if s["unchanged"] == s["replayed"]]


def _summary(diff: BehaviorDiff, stats: dict) -> str:
    parts = []
    if stats["unchanged"] == stats["replayed"]:
        parts.append(f"The {stats['replayed']:,} replayed inputs give identical results, but that "
                     f"does not prove behavior is unchanged: see below." if diff.flags else
                     f"No behavior change: all {stats['replayed']:,} replayed inputs "
                     f"produce identical results.")
    else:
        parts.append(f"{stats['changed']:,} of {stats['replayed']:,} inputs changed "
                     f"({stats['pct_changed']}%).")
        if len(stats["groups"]) > 1:
            changed = [g for g, s in stats["groups"].items() if s["changed"]]
            if changed:
                parts.append(f"Changes are in: {', '.join(changed)}.")
            if verified := _verified_groups(stats):
                parts.append(f"No change in: {', '.join(verified)}.")
    if stats["avg_delta"] is not None:
        parts.append(f"Average delta {_average(stats['avg_delta'], '+')}, "
                     f"largest {_money(Decimal(stats['max_abs_delta']))}.")
    for count, text in (
            (stats["error_changes"], "changed error behavior"),
            (stats["inconclusive"], "could not be compared"),
            (stats["same_error"], "raise the same error in both versions"),
            (stats["tolerated"], "differ within the tolerance"),
            (stats["changed_not_flagged"], "changed as expected or below flag-delta")):
        if count:
            parts.append(f"{count:,} input(s) {text}.")
    if diff.flagged:
        parts.append(f"**{len(diff.flagged):,} flagged row(s) need a human decision "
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
        + "".join(f"{stats[key]:,} {name} · " for key, name in (
            ("tolerated", "within tolerance"), ("same_error", "same error"),
            ("inconclusive", "inconclusive")) if stats[key])
        + f"{stats['flagged']:,} flagged**",
        "",
        _cell(_summary(diff, stats), limit=None),
        "",
    ]
    if diff.flags:
        lines += ["### ⚠️ Not proven by this run — needs a human decision", "",
                  *(f"- {_cell(flag, limit=None)}" for flag in diff.flags), ""]
    if diff.notes:
        lines += ["Also worth knowing:", "",
                  *(f"- {_cell(note, limit=None)}" for note in diff.notes), ""]

    if len(stats["groups"]) > 1 or UNGROUPED not in stats["groups"]:
        lines += ["| Group | Replayed | Changed | % changed | Avg delta | Max \\|delta\\| |",
                  "|---|---:|---:|---:|---:|---:|"]
        for name, g in stats["groups"].items():
            avg = _average(g["avg_delta"], "+") if g["avg_delta"] is not None else "—"
            mx = _money(Decimal(g["max_abs_delta"])) if g["max_abs_delta"] is not None else "—"
            lines.append(f"| {_cell(name)} | {g['replayed']:,} | {g['changed']:,} | "
                         f"{g['pct_changed']}% | {avg} | {mx} |")
        lines.append("")

    if diff.flagged:
        lines += ["### ⚠️ Flagged — needs a human decision", "",
                  "Why: " + " · ".join(f"{n:,} {_cell(reason)}"
                                       for reason, n in stats["flag_reasons"].items()), ""]
        for r in diff.flagged[:max_rows]:
            where = r.group or f"#{r.index}"
            detail = f"{_cell(r.base_error or _fmt(r.base))} → {_cell(r.head_error or _fmt(r.head))}"
            if r.delta is not None:
                detail += f" ({_delta(r)})"
            lines.append(f"- **{_cell(where)}**{f' ({_cell(r.label)})' if r.label else ''}: {detail} "
                         f"— {_cell('; '.join(r.flags))}")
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
            lines.append(f"| {r.index} | {_cell(r.group or '')} | {_cell(r.label or '')} | "
                         f"{_cell(before)} | {_cell(after)} | {_delta(r)} |")
        lines += ["", "</details>", ""]

    clean = _verified_groups(stats)
    lines += ["### Verified unchanged", "",
              f"{stats['unchanged']:,} of {stats['replayed']:,} inputs produce "
              f"identical results"
              + (f", including every input in: {', '.join(clean)}." if clean
                 and len(stats["groups"]) > 1 else "."),
              "",
              f"_Replayed old vs new over the same corpus, {stats['replays']} times each. "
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
        "base": None if r.base_error else _fmt(r.base),
        "head": None if r.head_error else _fmt(r.head),
        "delta": None if r.delta is None else str(r.delta),
        "base_error": r.base_error, "head_error": r.head_error,
        "flags": r.flags,
    }
