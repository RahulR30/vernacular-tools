# Behavior diff example

Synthetic checkout pricing. No real data.

- `pricing_base.py` — CA recycling fee is $2.50 per order.
- `pricing_head.py` — fee rises to $3.00 (intended), but the fee condition was
  widened to include OR, which has no fee (planted bug).
- `pricing_head_fixed.py` — the intended change only.
- `corpus.json` — 200 synthetic orders. Or generate 10,000 on the fly.
- `sample-report.md` — real output of the buggy run below.

## Run it

From the repo root:

```bash
# Buggy head: exits 1, OR orders flagged
python3 -m vernacular.behavior diff \
  --base-file examples/behavior/pricing_base.py \
  --head-file examples/behavior/pricing_head.py \
  --function pricing:compute_total \
  --synthetic orders --count 10000 \
  --expect-group CA \
  --out report.md

# Fixed head: exits 0, only CA moves, by exactly $0.50
python3 -m vernacular.behavior diff \
  --base-file examples/behavior/pricing_base.py \
  --head-file examples/behavior/pricing_head_fixed.py \
  --function pricing:compute_total \
  --synthetic orders --count 10000 \
  --expect-group CA
```

Buggy run output (actual):

```
replayed 10,000, changed 1,275, flagged 661
```

Report headline:

> **10,000 replayed · 1,275 changed (12.75%) · 8,725 verified unchanged · 661 flagged**
>
> 1,275 of 10,000 inputs changed (12.75%). Changes are in: CA, OR. No change in:
> AZ, CO, FL, IL, NV, NY, TX, WA. Average delta +1.80, largest 3.00. 614 changed input(s) matched no flag rule.

CA moved +$0.50 (the intended fee rise). Every changed OR order moved +$3.00 —
the bug. `--expect-group CA` is what flags them: you declare where change is
allowed, Vernacular proves everywhere else is untouched.

## Against real git refs

```bash
python3 -m vernacular.behavior diff \
  --repo /path/to/repo --base main --head my-pr-branch \
  --function billing.tax:compute_total \
  --corpus corpus.json --expect-group CA --out report.md
```

Add `--path src` if the package lives under `src/`. Exit code is 1 when flagged rows exist, 0 when nothing is
flagged, 2 on an error. Use it as a CI gate.
