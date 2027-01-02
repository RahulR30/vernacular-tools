# Design partner quickstart

Behavior diff for pull requests: replay old vs new logic over the same inputs,
diff outputs, flag what needs a human. Don't summarize the change, run it.

## Install (5 minutes)

1. Add `vernacular.yml` at your repo root:

   ```yaml
   function: billing.tax:compute_total
   corpus: tests/fixtures/orders.json   # or: synthetic: orders
   expect: {CA: +0.50}                  # the change this PR should make; or +1%
   ```

   Without `expect`, every change is flagged. With it, a group may make exactly the stated change, and
   anything else is flagged. Remove the line once the PR is merged, or the next PR may make that change too.

   Corpus format: JSON list of `{"args": [...], "kwargs": {...},
   "group": "CA", "label": "..."}`. Or `synthetic: orders` + `count: 10000`
   for generated orders. No production data needed.
   The corpus path is relative to the config file.

   Optional settings:

   | Setting | Meaning |
   |---|---|
   | `path: src` | Folder to import from |
   | `base-function: billing.old:total` | Where the function was before this PR, if it was renamed or moved |
   | `env: [RATE_TABLE]` | Environment variables your function needs. No others are passed on |
   | `expect-groups: [CA]` | Groups that may change, without an amount. Numeric changes there are still flagged |
   | `flag-delta: 5` | Lets smaller numeric changes through where no amount is stated |
   | `tolerance`, `replays`, `per-call-timeout`, `overall-timeout`, `seed` | See `diff --help` |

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
           with: { fetch-depth: 0, persist-credentials: false }
         - uses: actions/setup-python@v6
           with: { python-version: "3.12" }
         - uses: RahulR30/vernacular-tools@main
   ```

   - Keep `fetch-depth: 0`: the base is the commit the PR branched from.
   - Keep `persist-credentials: false`: otherwise checkout leaves a token on disk that the code can read.
   - Keep `on: pull_request`. `pull_request_target` would run untrusted code with access to your secrets.
   - If your function imports third-party packages, install them in a step before the last one.
   - To check several functions, write one config for each and list them. Each gets its own comment:

     ```yaml
     - uses: RahulR30/vernacular-tools@main
       with:
         config: |
           vernacular.yml
           checks/fees.yml
     ```

3. Open a PR touching the configured function. Vernacular posts one comment
   (updated in place on new pushes) and fails the check when something
   needs a human. Config/run errors exit 2, distinct from flagged (1) and clean (0), and
   the comment then says nothing was checked. The report is also in the job summary.

Limits:

- PRs from forks get a read-only token, so no comment: the check and the job summary still work.
- The config and corpus are read from the PR itself. A PR that widens `expect`, raises
  `flag-delta` or trims the corpus weakens its own check, so review changes to those files.
- A function that is new in the PR has nothing to be compared with, so the check reports an error.
- The Action doesn't keep the JSON report yet. For the weekly report below, run the command line with
  `--json-out`.

Python only, pure functions. Early: no GitHub App, intent is rule-based
(`expect`), corpus is yours or synthetic.

## Feedback loop

For every flagged row, the reviewer marks one label:

- `intended` — change was meant to happen
- `bug` — unintended change caught pre-merge
- `noise` — false alarm

Record labels in the run JSON, either top-level counts
(`"feedback": {"intended": 3, "bug": 1, "noise": 0}`) or per flagged row
(`"feedback": "bug"`). Save each PR's JSON report. Each file counts as one PR, so keep only the last run. Weekly:

```bash
python3 -m vernacular.behavior weekly runs/*.json --out weekly.md
```

Output: PRs checked, replayed/changed/flagged, auto-clearable %, defects
caught, false-alarm rate.
