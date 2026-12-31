#!/usr/bin/env bash
# Exit codes: 0 nothing flagged, 1 flagged, 2 error.
set -uo pipefail
report="$RUNNER_TEMP/vernacular-report.md"
json="$RUNNER_TEMP/vernacular-report.json"
log="$RUNNER_TEMP/vernacular-error.log"
rm -f "$report" "$json" "$log"
config="$CONFIG"
[ "${config#/}" = "$config" ] && config="$GITHUB_WORKSPACE/$config"

diff() {
  if [ -z "$BASE_SHA" ] || [ -z "$HEAD_SHA" ]; then
    echo "error: no pull request in this event; run on: pull_request" >&2
    return 2
  fi
  local base
  if ! base=$(git -C "$GITHUB_WORKSPACE" merge-base "$BASE_SHA" "$HEAD_SHA"); then
    echo "error: no common ancestor of base and head; use actions/checkout with fetch-depth: 0" >&2
    return 2
  fi
  # Run from the action's folder, so files in the target repo can't shadow this package or the stdlib.
  cd "$GITHUB_ACTION_PATH" || return 2
  python3 -m vernacular.behavior run --config "$config" --repo "$GITHUB_WORKSPACE" \
    --base "$base" --head "$HEAD_SHA" --out "$report" --json-out "$json"
}

(diff) 2> "$log"
code=$?
cat "$log" >&2

# A crash also exits 1: without a report it is an error, not a flag.
if { [ "$code" != 0 ] && [ "$code" != 1 ]; } || [ ! -s "$json" ] || [ ! -s "$report" ]; then
  code=2
  {
    echo "## Vernacular behavior diff"
    echo
    echo "**Not checked: the run failed for \`$HEAD_SHA\`.** Nothing was compared, so this says nothing about whether behavior changed."
    echo
    tail -n 1 "$log" | cut -c 1-1000 | sed 's/^/    /'
  } > "$report"
else
  python3 -c "import json,sys;print('flagged=%d' % json.load(open(sys.argv[1]))['flagged'])" "$json" >> "$GITHUB_OUTPUT"
fi

cat "$report" >> "$GITHUB_STEP_SUMMARY"
if [ -n "$PR_NUMBER" ] && ! bash "$GITHUB_ACTION_PATH/scripts/post-comment.sh" "$report"; then
  echo "::warning::Could not post the PR comment. It needs pull-requests: write, which PRs from forks don't get. The report is in the job summary."
fi

if [ "$code" = 2 ]; then
  echo "::error::Vernacular run failed (exit 2), nothing was compared: $(tail -n 1 "$log" | cut -c 1-500)"
  exit 2
fi
if [ "$code" = 1 ] && [ "$FAIL_ON_FLAGGED" = "true" ]; then
  echo "::error::Flagged behavior changes need a human decision. See the report in the job summary."
  exit 1
fi
exit 0
