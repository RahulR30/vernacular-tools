# Design partner quickstart

Behavior diff for pull requests: replay old vs new logic over the same inputs,
diff outputs, flag what needs a human. Don't summarize the change, run it.

## Install (5 minutes)

1. Add `vernacular.yml` at your repo root:

   ```yaml
   function: billing.tax:compute_total
   corpus: tests/fixtures/orders.json   # or: synthetic: orders
   expect-groups: [CA]                  # groups allowed to change
   ```

   Without `expect-groups`, every change is flagged. With it, changes outside those groups are always
   flagged, and numeric changes inside them only from `flag-delta` (default 5) up. Setting `flag-delta`
   without `expect-groups` lets smaller changes through.

   Corpus format: JSON list of `{"args": [...], "kwargs": {...},
   "group": "CA", "label": "..."}`. Or `synthetic: orders` + `count: 10000`
   for generated orders. No production data needed.

2. Add `.github/workflows/vernacular.yml`:

   ```yaml
   name: Vernacular behavior diff
   on: pull_request
   permissions:
     contents: read
     pull-requests: write
   jobs:
     behavior-diff:
       runs-on: ubuntu-latest
       steps:
         - uses: actions/checkout@v5
           with: { fetch-depth: 0 }
         - uses: actions/setup-python@v6
           with: { python-version: "3.12" }
         - uses: RahulR30/vernacular-tools@main
   ```

   Keep `fetch-depth: 0`: the base is the commit the PR branched from. If your function imports
   third-party packages, install them in a step before the last one.

3. Open a PR touching the configured function. Vernacular posts one comment
   (updated in place on new pushes) and fails the check when flagged rows
   exist. Config/run errors exit 2, distinct from flagged (1) and clean (0), and
   the comment then says nothing was checked. The report is also in the job summary.

Limits:

- PRs from forks get a read-only token, so no comment: the check and the job summary still work.
- The config and corpus are read from the PR itself. A PR that widens `expect-groups`, raises
  `flag-delta` or trims the corpus weakens its own check, so review changes to those files.

Python only, pure functions. Early: no GitHub App, intent is rule-based
(`expect-groups`, delta threshold), corpus is yours or synthetic.

## Feedback loop

For every flagged row, the reviewer marks one label:

- `intended` — change was meant to happen
- `bug` — unintended change caught pre-merge
- `noise` — false alarm

Record labels in the run JSON, either top-level counts
(`"feedback": {"intended": 3, "bug": 1, "noise": 0}`) or per flagged row
(`"feedback": "bug"`). Save each PR's JSON report; weekly:

```bash
python3 -m vernacular.behavior weekly runs/*.json --out weekly.md
```

Output: PRs checked, replayed/changed/flagged, auto-clearable %, defects
caught, false-alarm rate.

## Validation criteria (agree upfront, 3 weeks)

Pass if either: at least one real unintended change caught pre-merge, or
reviewers say reports changed how they review **and** false alarms stay below
catches (intended + bug). Fail means we stop and learn why. No free forever.

## Paid pilot ask

"We'll run it on your real PRs for 3 weeks, free. You mark flags intended,
bug, or noise. If it catches nothing and saves no time, we stop. If it works,
paid pilot is $500–1,500, then per-repo pricing. Fair?"
