from __future__ import annotations

import json
from pathlib import Path

LABELS = ("intended", "bug", "noise")


def load_runs(paths: list[str | Path]) -> list[dict]:
    runs = []
    for p in paths:
        try:
            data = json.loads(Path(p).read_text())
        except (OSError, ValueError) as e:
            raise ValueError(f"cannot load run {p}: {e}") from e
        if not isinstance(data, dict) or "replayed" not in data:
            raise ValueError(f"{p}: not a vernacular run JSON (missing 'replayed')")
        runs.append(data)
    return runs


def feedback_counts(run: dict) -> dict[str, int]:
    counts = {label: 0 for label in LABELS}
    top = run.get("feedback") or {}
    for label in LABELS:
        counts[label] += int(top.get(label, 0))
    for row in run.get("flagged_rows", []):
        label = row.get("feedback")
        if label in counts:
            counts[label] += 1
    return counts


def summarize(runs: list[dict]) -> dict:
    fb = {label: sum(feedback_counts(r)[label] for r in runs) for label in LABELS}
    labeled = sum(fb.values())
    return {
        "runs": len(runs),
        "replayed": sum(int(r["replayed"]) for r in runs),
        "changed": sum(int(r.get("changed", 0)) for r in runs),
        "flagged": sum(int(r.get("flagged", 0)) for r in runs),
        "clean_runs": sum(1 for r in runs if not r.get("needs_review", r.get("flagged"))),
        "feedback": fb,
        "labeled": labeled,
        "false_alarm_rate": round(fb["noise"] / labeled, 3) if labeled else None,
    }


def render_weekly(runs: list[dict]) -> str:
    s = summarize(runs)
    fb = s["feedback"]
    clear = round(100 * s["clean_runs"] / s["runs"], 1) if s["runs"] else 0
    lines = [
        "## Vernacular weekly report",
        "",
        f"- PRs checked: {s['runs']}",
        f"- Inputs replayed: {s['replayed']:,}",
        f"- Changed rows: {s['changed']:,}",
        f"- Flagged rows: {s['flagged']:,}",
        f"- Auto-clearable PRs (no flags): {s['clean_runs']} ({clear}%)",
        f"- Feedback labels: intended {fb['intended']}, bug {fb['bug']}, "
        f"noise {fb['noise']}",
        f"- Defects caught pre-merge (bug): {fb['bug']}",
    ]
    if s["false_alarm_rate"] is not None:
        lines.append(f"- False-alarm rate (noise / labeled): "
                     f"{s['false_alarm_rate']:.1%}")
    else:
        lines.append("- False-alarm rate: no labels yet — mark flagged rows "
                     "intended / bug / noise")
    verdict = ("validation met: real defects caught" if fb["bug"] else
               "validation not yet met: no bug labels")
    lines += ["", f"**{verdict}.**", ""]
    return "\n".join(lines)
