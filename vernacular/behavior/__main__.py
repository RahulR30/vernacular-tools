"""CLI: python -m vernacular.behavior diff ...

Exit codes: 0 = nothing flagged, 1 = something needs a human decision,
2 = usage/runtime error, including "nothing could be compared".
"""
from __future__ import annotations

import argparse
import sys
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import Any

from vernacular.behavior.config import amount, count, load_config, seconds, split_target
from vernacular.behavior.core import BehaviorDiff, Side, behavior_diff
from vernacular.behavior.corpus import CorpusItem, load_corpus, synthetic_orders
from vernacular.behavior.expect import Expected, parse_expected
from vernacular.behavior.report import render_json, render_markdown
from vernacular.behavior.weekly import load_runs, render_weekly


def _argument(convert: Callable[[str], Any]) -> Callable[[str], Any]:
    def parse(text: str) -> Any:
        try:
            return convert(text)
        except ValueError as e:
            raise argparse.ArgumentTypeError(str(e)) from e
    return parse


def _group_change(text: str) -> tuple[str, Expected]:
    group, _, change = text.rpartition("=")
    if not group:
        raise ValueError(f"{text!r} must look like GROUP=CHANGE, e.g. CA=+0.50")
    return group, parse_expected(change)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="vernacular.behavior",
                                     description="Behavior diff for pull requests.")
    sub = parser.add_subparsers(dest="command", required=True)
    d = sub.add_parser("diff", help="replay base vs head over a corpus and diff outputs")
    d.set_defaults(run=_diff)
    d.add_argument("--repo", help="path to the git repo (with --base/--head)")
    d.add_argument("--base", help="base git ref")
    d.add_argument("--head", help="head git ref")
    d.add_argument("--base-file", help="base version as a plain .py file (instead of refs)")
    d.add_argument("--head-file", help="head version as a plain .py file (instead of refs)")
    d.add_argument("--function", required=True, type=_argument(split_target),
                   help="module:function, e.g. billing.tax:compute_total")
    d.add_argument("--base-function", help="module:function in base, if it was renamed or moved")
    source = d.add_mutually_exclusive_group(required=True)
    source.add_argument("--corpus", help="JSON corpus file")
    source.add_argument("--synthetic", choices=["orders"],
                        help="generate a synthetic corpus instead of --corpus")
    d.add_argument("--count", type=_argument(count), default=10000, help="synthetic corpus size")
    d.add_argument("--seed", type=int, default=0)
    d.add_argument("--expect", action="append", default=[], type=_argument(_group_change),
                   metavar="GROUP=CHANGE",
                   help="the change a group should make, e.g. CA=+0.50 or CA=+1%% (repeatable); "
                        "any other change is flagged")
    d.add_argument("--expect-group", action="append", default=[], dest="expect_groups",
                   help="group allowed to change, without saying by how much: numeric changes of "
                        "--flag-delta or more are still flagged (repeatable)")
    d.add_argument("--flag-delta", type=_argument(amount), default=Decimal("0"),
                   help="flag numeric deltas at or above this absolute value "
                        "(default 0: every numeric change)")
    d.add_argument("--tolerance", type=_argument(amount), default=Decimal("0"),
                   help="ignore numeric deltas at or below this (default 0)")
    d.add_argument("--per-call-timeout", type=_argument(seconds), default=2.0, metavar="SECONDS")
    d.add_argument("--overall-timeout", type=_argument(seconds), default=600.0, metavar="SECONDS",
                   help="limit for one replay of one version (default 600)")
    d.add_argument("--replays", type=int, default=3,
                   help="times to replay each version when checking that results are "
                        "reproducible (default 3, minimum 2)")
    d.add_argument("--path", action="append", default=[], metavar="DIR",
                   help="directory inside the checkout to import from, e.g. src (repeatable)")
    d.add_argument("--env", action="append", default=[], metavar="NAME",
                   help="environment variable to pass to the code under test (repeatable)")
    d.add_argument("--out", help="write the report here (.md or .json); default stdout")
    d.add_argument("--json-out", help="also write the JSON report here")
    r = sub.add_parser("run", help="run from a vernacular.yml config (CI / Action)")
    r.set_defaults(run=_run)
    r.add_argument("--config", default="vernacular.yml")
    r.add_argument("--repo", required=True)
    r.add_argument("--base", required=True)
    r.add_argument("--head", required=True)
    r.add_argument("--out")
    r.add_argument("--json-out")
    w = sub.add_parser("weekly", help="summarize run JSON files as Markdown")
    w.set_defaults(run=_weekly)
    w.add_argument("runs", nargs="+")
    w.add_argument("--out")
    return parser


DIFF_OPTIONS = ("seed", "tolerance", "flag_delta", "expect_groups", "path", "env", "replays",
                "per_call_timeout", "overall_timeout", "base_function")


def _diff(args: argparse.Namespace) -> int:
    files, refs = (args.base_file, args.head_file), (args.repo, args.base, args.head)
    if all(files) and not any(refs):
        base, head = Side("base", file=args.base_file), Side("head", file=args.head_file)
    elif all(refs) and not any(files):
        base = Side("base", repo=args.repo, ref=args.base)
        head = Side("head", repo=args.repo, ref=args.head)
    else:
        raise ValueError("give either --repo, --base and --head, or --base-file and --head-file")
    if args.base_function:
        split_target(args.base_function)
    items = synthetic_orders(args.count, seed=args.seed) if args.synthetic else _load(args.corpus)
    options = {name: getattr(args, name) for name in DIFF_OPTIONS}
    diff = behavior_diff(base, head, *args.function, items, expect=dict(args.expect), **options)
    return _report(diff, args)


def _run(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    items = (synthetic_orders(cfg.count, seed=cfg.options.get("seed", 0)) if cfg.synthetic
             else _load(cfg.corpus_path()))
    diff = behavior_diff(Side("base", repo=args.repo, ref=args.base),
                         Side("head", repo=args.repo, ref=args.head),
                         *split_target(cfg.function), items, **cfg.options)
    return _report(diff, args)


def _weekly(args: argparse.Namespace) -> int:
    _write(args.out, render_weekly(load_runs(args.runs)))
    return 0


def _load(path: str | Path) -> list[CorpusItem]:
    try:
        return load_corpus(path)
    except (OSError, ValueError) as e:
        raise ValueError(f"cannot load corpus: {e}") from e


def _write(path: str | None, text: str) -> None:
    if path:
        Path(path).write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)


def _report(diff: BehaviorDiff, args: argparse.Namespace) -> int:
    as_json = args.out and args.out.endswith(".json")
    _write(args.out, render_json(diff) if as_json else render_markdown(diff))
    if args.json_out:
        _write(args.json_out, render_json(diff))
    stats = diff.stats()
    counts = [f"{name} {stats[key]:,}" for name, key in (
        ("replayed", "replayed"), ("changed", "changed"), ("same error", "same_error"),
        ("inconclusive", "inconclusive"), ("flagged", "flagged"))
        if stats[key] or name not in ("same error", "inconclusive")]
    print(", ".join(counts), file=sys.stderr)
    for flag in diff.flags:
        print(f"not proven: {flag}", file=sys.stderr)
    return 1 if diff.needs_review else 0


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        return args.run(args)
    except Exception as e:  # noqa: BLE001 - a crash must not look like "flagged"
        print(f"error: {str(e) or type(e).__name__}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
