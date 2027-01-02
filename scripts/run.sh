#!/usr/bin/env bash
# Writes one report per config. Exit codes: 0 nothing flagged, 1 flagged, 2 error.
set -uo pipefail
out="$RUNNER_TEMP/vernacular"
mkdir -p "$out"
rm -f "$out"/*.md "$out"/*.json "$out"/*.log
worst=0 flagged=0 n=0

replay() {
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
  python3 -m vernacular.behavior run --config "$1" --repo "$GITHUB_WORKSPACE" \
    --base "$base" --head "$HEAD_SHA" --out "$2.md" --json-out "$2.json"
}

check() {
  local config="$1" name="$out/$n" code
  case "$config" in /*) ;; *) config="$GITHUB_WORKSPACE/$config" ;; esac
  (replay "$config" "$name") 2> "$name.log"
  code=$?
  cat "$name.log" >&2
  # Without both reports it is an error, whatever the exit code.
  if { [ "$code" != 0 ] && [ "$code" != 1 ]; } || [ ! -s "$name.json" ] || [ ! -s "$name.md" ]; then
    code=2
    {
      echo "## Vernacular behavior diff"
      echo
      echo "**Not checked: the run failed for \`$HEAD_SHA\`.** Nothing was compared, so this says nothing about whether behavior changed."
      echo
      tail -n 1 "$name.log" | cut -c 1-1000 | sed 's/^/    /'
    } > "$name.md"
    echo "::error::Vernacular run failed for $1 (exit 2), nothing was compared: $(tail -n 1 "$name.log" | cut -c 1-500)"
  else
    flagged=$((flagged + $(python3 -c "import json,sys;print(json.load(open(sys.argv[1]))['flagged'])" "$name.json")))
  fi
  cat "$name.md" >> "$GITHUB_STEP_SUMMARY"
  # The first line tells this config's comment from the others.
  local marker="<!-- vernacular-behavior-diff -->"
  [ "$1" = vernacular.yml ] || marker="<!-- vernacular-behavior-diff: ${1//--/-} -->"
  printf '%s\n' "$marker" | cat - "$name.md" > "$name.comment.md" && mv "$name.comment.md" "$name.md"
  [ "$code" -le "$worst" ] || worst=$code
}

while read -r config || [ -n "$config" ]; do
  [ -n "$config" ] || continue
  n=$((n + 1))
  check "$config"
done <<< "$CONFIG"

if [ "$n" = 0 ]; then
  echo "::error::No config given"
  exit 2
fi
[ "$worst" = 2 ] && exit 2
echo "flagged=$flagged" >> "$GITHUB_OUTPUT"
if [ "$worst" = 1 ] && [ "$(printf '%s' "$FAIL_ON_FLAGGED" | tr '[:upper:]' '[:lower:]')" != false ]; then
  echo "::error::Behavior changes need a human decision. See the report in the job summary."
  exit 1
fi
exit 0
