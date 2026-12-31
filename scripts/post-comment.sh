#!/usr/bin/env bash
set -euo pipefail
report="$1"
marker="<!-- vernacular-behavior-diff -->"
body="$RUNNER_TEMP/vernacular-comment.md"
{ echo "$marker"; cat "$report"; } > "$body"
pr="$PR_NUMBER"
repo="$GITHUB_REPOSITORY"
id=$(gh api "repos/$repo/issues/$pr/comments" --paginate \
  --jq ".[] | select(.body | startswith(\"$marker\")) | .id" | head -1)
if [ -n "$id" ]; then
  gh api -X PATCH "repos/$repo/issues/comments/$id" -F body=@"$body" >/dev/null
else
  gh api -X POST "repos/$repo/issues/$pr/comments" -F body=@"$body" >/dev/null
fi
