"""CLI: python -m vernacular.behavior diff ...

Exit codes: 0 = no flagged rows, 1 = flagged rows need a human decision,
2 = usage/runtime error, including "nothing could be compared". Wire it into CI as a gate on money-logic PRs.
"""
from __future__ import annotations

import argparse
import sys
from decimal import Decimal, InvalidOperation
from pathlib import Path

from vernacular.behavior.core import Side, behavior_diff
from vernacular.behavior.corpus import load_corpus, synthetic_orders
from vernacular.behavior.report import render_json, render_markdown


def _amount(text: str) -> Decimal:
    try:
        value = Decimal(text)
    except InvalidOperation:
        value = Decimal("NaN")
    if not value.is_finite() or value < 0:
        raise argparse.ArgumentTypeError(f"{text!r} is not a number of 0 or more")
    return value


def _seconds(text: str) -> float:
    value = float(text)
    if not 0 < value < float("inf"):
        raise argparse.ArgumentTypeError(f"{text!r} is not a positive number of seconds")
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="vernacular.behavior",
                                     description="Behavior diff for pull requests.")
    sub = parser.add_subparsers(dest="command", required=True)
    d = sub.add_parser("diff", help="replay base vs head over a corpus and diff outputs")
    d.add_argument("--repo", help="path to the git repo (with --base/--head)")
    d.add_argument("--base", help="base git ref")
    d.add_argument("--head", help="head git ref")
    d.add_argument("--base-file", help="base version as a plain .py file (instead of refs)")
    d.add_argument("--head-file", help="head version as a plain .py file (instead of refs)")
    d.add_argument("--function", required=True,
                   help="module:function, e.g. billing.tax:compute_total")
    d.add_argument("--corpus", help="JSON corpus file")
    d.add_argument("--synthetic", choices=["orders"],
                   help="generate a synthetic corpus instead of --corpus")
    d.add_argument("--count", type=int, default=10000, help="synthetic corpus size")
    d.add_argument("--seed", type=int, default=0)
    d.add_argument("--expect-group", action="append", default=[],
                   help="group(s) allowed to change; changes elsewhere are flagged "
                        "(repeatable)")
    d.add_argument("--flag-delta", type=_amount, default=Decimal("5"),
                   help="flag numeric deltas at or above this absolute value (default 5)")
    d.add_argument("--tolerance", type=_amount, default=Decimal("0"),
                   help="ignore numeric deltas at or below this (default 0)")
    d.add_argument("--per-call-timeout", type=_seconds, default=2.0, metavar="SECONDS")
    d.add_argument("--overall-timeout", type=_seconds, default=600.0, metavar="SECONDS",
                   help="limit for one replay of one version (default 600)")
    d.add_argument("--replays", type=int, default=3,
                   help="times to replay each version when checking that results are "
                        "reproducible (default 3, minimum 2)")
    d.add_argument("--path", action="append", default=[], metavar="DIR",
                   help="directory inside the checkout to import from, e.g. src (repeatable)")
    d.add_argument("--out", help="write the report here (.md or .json); default stdout")
    d.add_argument("--json-out", help="also write the JSON report here")
    args = parser.parse_args(argv)

    module, sep, function = args.function.partition(":")
    if not sep or not module or not function:
        parser.error("--function must look like module:function")

    if args.base_file or args.head_file:
        if not (args.base_file and args.head_file):
            parser.error("--base-file and --head-file go together")
        base = Side("base", file=args.base_file)
        head = Side("head", file=args.head_file)
    elif args.repo and args.base and args.head:
        base = Side("base", repo=args.repo, ref=args.base)
        head = Side("head", repo=args.repo, ref=args.head)
    else:
        parser.error("give --repo/--base/--head or --base-file/--head-file")

    if args.synthetic == "orders":
        if args.count < 1:
            parser.error("--count must be at least 1")
        items = synthetic_orders(args.count, seed=args.seed)
    elif args.corpus:
        try:
            items = load_corpus(args.corpus)
        except (OSError, ValueError) as e:
            print(f"error: cannot load corpus: {e}", file=sys.stderr)
            return 2
    else:
        parser.error("give --corpus or --synthetic orders")

    try:
        diff = behavior_diff(base, head, module, function, items,
                             seed=args.seed,
                             per_call_timeout=args.per_call_timeout,
                             overall_timeout=args.overall_timeout,
                             path=args.path,
                             replays=args.replays,
                             tolerance=args.tolerance,
                             flag_delta=args.flag_delta,
                             expect_groups=args.expect_group)
    except Exception as e:  # noqa: BLE001 - a crash must not look like "flagged"
        print(f"error: {e}", file=sys.stderr)
        return 2

    try:
        if args.out and args.out.endswith(".json"):
            Path(args.out).write_text(render_json(diff))
        elif args.out:
            Path(args.out).write_text(render_markdown(diff))
        else:
            sys.stdout.write(render_markdown(diff))
        if args.json_out:
            Path(args.json_out).write_text(render_json(diff))
    except OSError as e:
        print(f"error: cannot write report: {e}", file=sys.stderr)
        return 2

    stats = diff.stats()
    print(f"replayed {stats['replayed']:,}, changed {stats['changed']:,}, "
          + (f"inconclusive {stats['inconclusive']:,}, " if stats["inconclusive"] else "")
          + f"flagged {stats['flagged']:,}", file=sys.stderr)
    return 1 if diff.flagged else 0


if __name__ == "__main__":
    raise SystemExit(main())
