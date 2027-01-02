## Vernacular behavior diff

`pricing:compute_total` · base `examples/behavior/pricing_base.py` → head `examples/behavior/pricing_head.py`

**10,000 replayed · 1,275 changed (12.75%) · 8,725 verified unchanged · 661 flagged**

1,275 of 10,000 inputs changed (12.75%). Changes are in: CA, OR. No change in: AZ, CO, FL, IL, NV, NY, TX, WA. Average delta +1.80, largest 3.00. 614 input(s) changed as expected or below flag-delta. **661 flagged row(s) need a human decision before merge.**

| Group | Replayed | Changed | % changed | Avg delta | Max \|delta\| |
|---|---:|---:|---:|---:|---:|
| AZ | 1,022 | 0 | 0.0% | — | — |
| CA | 946 | 614 | 64.9% | +0.50 | 0.50 |
| CO | 1,054 | 0 | 0.0% | — | — |
| FL | 974 | 0 | 0.0% | — | — |
| IL | 1,011 | 0 | 0.0% | — | — |
| NV | 1,033 | 0 | 0.0% | — | — |
| NY | 966 | 0 | 0.0% | — | — |
| OR | 1,006 | 661 | 65.71% | +3.00 | 3.00 |
| TX | 977 | 0 | 0.0% | — | — |
| WA | 1,011 | 0 | 0.0% | — | — |

### ⚠️ Flagged — needs a human decision

Why: 661 changed outside expected group(s) · 661 numeric change

- **OR** (zero subtotal): 0.00 → 3.00 (+3.00) — changed outside expected group(s): CA; numeric change: +3.0
- **OR** (one cent): 0.01 → 3.01 (+3.00) — changed outside expected group(s): CA; numeric change: +3.00
- **OR** (half-cent boundary): 10.01 → 13.01 (+3.00) — changed outside expected group(s): CA; numeric change: +3.00
- **OR** (half-cent boundary): 100.00 → 103.00 (+3.00) — changed outside expected group(s): CA; numeric change: +3.0
- **OR** (large order): 9999.99 → 10002.99 (+3.00) — changed outside expected group(s): CA; numeric change: +3.00
- **OR** (three items, repeating cents): 33.33 → 36.33 (+3.00) — changed outside expected group(s): CA; numeric change: +3.00
- **OR** (seven items): 100.00 → 103.00 (+3.00) — changed outside expected group(s): CA; numeric change: +3.0
- **OR**: 36.91 → 39.91 (+3.00) — changed outside expected group(s): CA; numeric change: +3.00
- **OR**: 365.53 → 368.53 (+3.00) — changed outside expected group(s): CA; numeric change: +3.00
- **OR**: 343.87 → 346.87 (+3.00) — changed outside expected group(s): CA; numeric change: +3.00
- **OR**: 22.01 → 25.01 (+3.00) — changed outside expected group(s): CA; numeric change: +3.00
- **OR**: 131.00 → 134.00 (+3.00) — changed outside expected group(s): CA; numeric change: +3.0
- **OR**: 448.94 → 451.94 (+3.00) — changed outside expected group(s): CA; numeric change: +3.00
- **OR**: 233.00 → 236.00 (+3.00) — changed outside expected group(s): CA; numeric change: +3.0
- **OR**: 221.00 → 224.00 (+3.00) — changed outside expected group(s): CA; numeric change: +3.0
- **OR**: 430.14 → 433.14 (+3.00) — changed outside expected group(s): CA; numeric change: +3.00
- **OR**: 160.48 → 163.48 (+3.00) — changed outside expected group(s): CA; numeric change: +3.00
- **OR**: 808.00 → 811.00 (+3.00) — changed outside expected group(s): CA; numeric change: +3.0
- **OR**: 368.90 → 371.90 (+3.00) — changed outside expected group(s): CA; numeric change: +3.0
- **OR**: 141.00 → 144.00 (+3.00) — changed outside expected group(s): CA; numeric change: +3.0
- **OR**: 472.28 → 475.28 (+3.00) — changed outside expected group(s): CA; numeric change: +3.00
- **OR**: 20.12 → 23.12 (+3.00) — changed outside expected group(s): CA; numeric change: +3.00
- **OR**: 283.45 → 286.45 (+3.00) — changed outside expected group(s): CA; numeric change: +3.00
- **OR**: 193.00 → 196.00 (+3.00) — changed outside expected group(s): CA; numeric change: +3.0
- **OR**: 568.00 → 571.00 (+3.00) — changed outside expected group(s): CA; numeric change: +3.0
- **OR**: 441.01 → 444.01 (+3.00) — changed outside expected group(s): CA; numeric change: +3.00
- **OR**: 13.13 → 16.13 (+3.00) — changed outside expected group(s): CA; numeric change: +3.00
- **OR**: 530.00 → 533.00 (+3.00) — changed outside expected group(s): CA; numeric change: +3.0
- **OR**: 194.44 → 197.44 (+3.00) — changed outside expected group(s): CA; numeric change: +3.00
- **OR**: 1.37 → 4.37 (+3.00) — changed outside expected group(s): CA; numeric change: +3.00
- **OR**: 68.00 → 71.00 (+3.00) — changed outside expected group(s): CA; numeric change: +3.0
- **OR**: 415.98 → 418.98 (+3.00) — changed outside expected group(s): CA; numeric change: +3.00
- **OR**: 407.42 → 410.42 (+3.00) — changed outside expected group(s): CA; numeric change: +3.00
- **OR**: 5.48 → 8.48 (+3.00) — changed outside expected group(s): CA; numeric change: +3.00
- **OR**: 490.53 → 493.53 (+3.00) — changed outside expected group(s): CA; numeric change: +3.00
- **OR**: 172.57 → 175.57 (+3.00) — changed outside expected group(s): CA; numeric change: +3.00
- **OR**: 172.68 → 175.68 (+3.00) — changed outside expected group(s): CA; numeric change: +3.00
- **OR**: 914.00 → 917.00 (+3.00) — changed outside expected group(s): CA; numeric change: +3.0
- **OR**: 350.80 → 353.80 (+3.00) — changed outside expected group(s): CA; numeric change: +3.0
- **OR**: 495.40 → 498.40 (+3.00) — changed outside expected group(s): CA; numeric change: +3.0
- **OR**: 241.14 → 244.14 (+3.00) — changed outside expected group(s): CA; numeric change: +3.00
- **OR**: 651.00 → 654.00 (+3.00) — changed outside expected group(s): CA; numeric change: +3.0
- **OR**: 268.70 → 271.70 (+3.00) — changed outside expected group(s): CA; numeric change: +3.0
- **OR**: 573.00 → 576.00 (+3.00) — changed outside expected group(s): CA; numeric change: +3.0
- **OR**: 92.67 → 95.67 (+3.00) — changed outside expected group(s): CA; numeric change: +3.00
- **OR**: 276.63 → 279.63 (+3.00) — changed outside expected group(s): CA; numeric change: +3.00
- **OR**: 268.55 → 271.55 (+3.00) — changed outside expected group(s): CA; numeric change: +3.00
- **OR**: 592.00 → 595.00 (+3.00) — changed outside expected group(s): CA; numeric change: +3.0
- **OR**: 73.33 → 76.33 (+3.00) — changed outside expected group(s): CA; numeric change: +3.00
- **OR**: 309.00 → 312.00 (+3.00) — changed outside expected group(s): CA; numeric change: +3.0
- …and 611 more flagged rows

<details><summary>Changed rows (1,275, showing 50)</summary>

| # | Group | Label | Before | After | Delta |
|---:|---|---|---:|---:|---:|
| 0 | CA | zero subtotal | 2.50 | 3.00 | +0.50 |
| 1 | CA | one cent | 2.51 | 3.01 | +0.50 |
| 2 | CA | half-cent boundary | 13.24 | 13.74 | +0.50 |
| 3 | CA | half-cent boundary | 109.75 | 110.25 | +0.50 |
| 4 | CA | large order | 10727.49 | 10727.99 | +0.50 |
| 7 | CA | three items, repeating cents | 38.25 | 38.75 | +0.50 |
| 8 | CA | seven items | 109.75 | 110.25 | +0.50 |
| 36 | OR | zero subtotal | 0.00 | 3.00 | +3.00 |
| 37 | OR | one cent | 0.01 | 3.01 | +3.00 |
| 38 | OR | half-cent boundary | 10.01 | 13.01 | +3.00 |
| 39 | OR | half-cent boundary | 100.00 | 103.00 | +3.00 |
| 40 | OR | large order | 9999.99 | 10002.99 | +3.00 |
| 43 | OR | three items, repeating cents | 33.33 | 36.33 | +3.00 |
| 44 | OR | seven items | 100.00 | 103.00 | +3.00 |
| 108 | CA |  | 15.78 | 16.28 | +0.50 |
| 109 | OR |  | 36.91 | 39.91 | +3.00 |
| 117 | CA |  | 151.58 | 152.08 | +0.50 |
| 137 | CA |  | 148.81 | 149.31 | +0.50 |
| 140 | OR |  | 365.53 | 368.53 | +3.00 |
| 144 | OR |  | 343.87 | 346.87 | +3.00 |
| 152 | OR |  | 22.01 | 25.01 | +3.00 |
| 177 | OR |  | 131.00 | 134.00 | +3.00 |
| 195 | OR |  | 448.94 | 451.94 | +3.00 |
| 197 | CA |  | 325.33 | 325.83 | +0.50 |
| 210 | CA |  | 476.52 | 477.02 | +0.50 |
| 221 | CA |  | 80.00 | 80.50 | +0.50 |
| 225 | OR |  | 233.00 | 236.00 | +3.00 |
| 236 | OR |  | 221.00 | 224.00 | +3.00 |
| 237 | CA |  | 190.78 | 191.28 | +0.50 |
| 243 | OR |  | 430.14 | 433.14 | +3.00 |
| 249 | OR |  | 160.48 | 163.48 | +3.00 |
| 250 | OR |  | 808.00 | 811.00 | +3.00 |
| 255 | OR |  | 368.90 | 371.90 | +3.00 |
| 258 | OR |  | 141.00 | 144.00 | +3.00 |
| 264 | CA |  | 397.18 | 397.68 | +0.50 |
| 265 | CA |  | 300.89 | 301.39 | +0.50 |
| 273 | CA |  | 27.64 | 28.14 | +0.50 |
| 287 | OR |  | 472.28 | 475.28 | +3.00 |
| 289 | OR |  | 20.12 | 23.12 | +3.00 |
| 293 | OR |  | 283.45 | 286.45 | +3.00 |
| 298 | CA |  | 186.25 | 186.75 | +0.50 |
| 299 | OR |  | 193.00 | 196.00 | +3.00 |
| 304 | OR |  | 568.00 | 571.00 | +3.00 |
| 313 | OR |  | 441.01 | 444.01 | +3.00 |
| 317 | OR |  | 13.13 | 16.13 | +3.00 |
| 318 | CA |  | 466.47 | 466.97 | +0.50 |
| 324 | CA |  | 574.14 | 574.64 | +0.50 |
| 327 | OR |  | 530.00 | 533.00 | +3.00 |
| 335 | CA |  | 328.68 | 329.18 | +0.50 |
| 336 | CA |  | 877.66 | 878.16 | +0.50 |

</details>

### Verified unchanged

8,725 of 10,000 inputs produce identical results, including every input in: AZ, CO, FL, IL, NV, NY, TX, WA.

_Replayed old vs new over the same corpus, 3 times each. Don't summarize the change, run it._
