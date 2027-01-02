# Vernacular

Behavior diff for pull requests that touch billing, tax, fees or pricing. It runs the old and the new version
of a Python function on the same inputs, compares the results to the cent, and flags what needs a human.

Don't summarize the change. Run it.

Early: Python only, pure functions, inputs you supply or synthetic ones. No GitHub App yet. What counts as
intended comes from rules you write, not from a model reading your ticket.

Needs Python 3.10 or newer, and nothing else. The command line sends nothing anywhere. The GitHub Action posts
one comment on your pull request.

## Try it

```bash
git clone https://github.com/RahulR30/vernacular-tools ~/vernacular
cd ~/vernacular
python3 -m vernacular.behavior diff \
  --base-file examples/behavior/pricing_base.py \
  --head-file examples/behavior/pricing_head.py \
  --function pricing:compute_total \
  --synthetic orders --expect CA=+0.50
```

The change was meant to raise California's fee by $0.50. It also hits Oregon, and the report shows it:
[examples/behavior](examples/behavior/README.md).

## On your repository

Run it from the clone, since it isn't an installable package yet:

```bash
cd ~/vernacular
python3 -m vernacular.behavior diff \
  --repo /path/to/repo --base main --head my-pr-branch \
  --function billing.tax:compute_total \
  --corpus /path/to/orders.json \
  --expect CA=+0.50 \
  --out report.md
```

- `--expect GROUP=CHANGE` states the change a group should make, such as `CA=+0.50` or `CA=+1%`.
- `--path src` handles a `src/` layout. `--json-out` also writes JSON.
- `python3 -m vernacular.behavior diff --help` lists the rest.

As a GitHub Action: [docs/design-partners.md](docs/design-partners.md).

## What gets flagged

- Every numeric change, unless it is exactly the one you stated with `--expect`.
- Changed errors, types, shapes, text, booleans, NaN, printed output, or edits to the arguments.
- Any change outside the groups you named.
- Results that can't be compared, aren't reproducible, or come from a class whose own code changed.
- Changed code that no input reached.
- Too many inputs (over 10%, or a whole group) that raise the same error in both versions.

`--expect-group CA` names a group without stating the amount, so its numeric changes are still flagged.
`--flag-delta 5` lets smaller numeric changes through where no amount is stated. They are counted, not flagged.

Exit codes: 0 nothing flagged, 1 something needs a human, 2 error or nothing to compare.

It is a check on the inputs you give it, not a proof. [docs/behavior-diff.md](docs/behavior-diff.md) lists what
it does not cover. The code under test runs in a separate process without your other environment variables, but
that is **not a security sandbox**: run it only on code you would run the tests of.

## Earlier work

Map, Gate and Audit, tools that helped coding agents reuse existing functions, are no longer maintained. They
are kept at the tag [`reuse-tools`](https://github.com/RahulR30/vernacular-tools/tree/reuse-tools) and have known
bugs. Map raised reuse by 10.6 points with gpt-4.1-mini (66 task chains), but by only 0.2 points with Claude Code
(20 chains), which is no measurable difference.

## Licence

MIT. See `LICENSE`.
