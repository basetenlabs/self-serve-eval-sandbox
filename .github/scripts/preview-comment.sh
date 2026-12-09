#!/usr/bin/env bash
# Writes the pull request's one preview comment, replacing the last one: preview-comment.sh <body>
# Needs GH_TOKEN, REPO and NUMBER.
set -euo pipefail
marker="<!-- eval-preview -->"
body="$marker
$1"
existing=$(gh api "repos/$REPO/issues/$NUMBER/comments" --paginate \
             --jq ".[] | select(.body | startswith(\"$marker\")) | .id" | head -1)
if [ -n "$existing" ]; then
  gh api -X PATCH "repos/$REPO/issues/comments/$existing" -f body="$body" > /dev/null
else
  gh api "repos/$REPO/issues/$NUMBER/comments" -f body="$body" > /dev/null
fi
