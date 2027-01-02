#!/usr/bin/env bash
# Posts or updates one PR comment per report. A failure to post only warns.
set -uo pipefail
comments="repos/$GITHUB_REPOSITORY/issues/$PR_NUMBER/comments"
body="$RUNNER_TEMP/vernacular-comment"

post() {
  # GitHub rejects comments over 65,536 characters.
  python3 - "$1" > "$body" <<'PY' || return
import sys
text = open(sys.argv[1], encoding="utf-8").read()
if len(text) > 60000:
    text = text[:60000].rsplit("\n", 1)[0] + "\n\n_Cut to fit a comment. The full report is in the job summary._\n"
sys.stdout.reconfigure(encoding="utf-8")
print(text, end="")
PY
  local ids id
  MARKER=$(head -n 1 "$1")
  export MARKER
  ids=$(gh api "$comments" --paginate --jq '.[] | select(.body | startswith(env.MARKER)) | .id') || return
  id=${ids%%$'\n'*}
  if [ -n "$id" ]; then
    gh api -X PATCH "repos/$GITHUB_REPOSITORY/issues/comments/$id" -F body=@"$body" > /dev/null
  else
    gh api -X POST "$comments" -F body=@"$body" > /dev/null
  fi
}

for report in "$RUNNER_TEMP"/vernacular/*.md; do
  [ -e "$report" ] || continue
  post "$report" || echo "::warning::Could not post the PR comment. It needs pull-requests: write, which PRs from forks don't get. The report is in the job summary."
done
