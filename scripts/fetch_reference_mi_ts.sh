#!/usr/bin/env bash
# Fetch the public Xiaomi claimer we study, for reading only.
#
# The file is AGPL-3.0 and this repository has no licence of its own, so it is
# never copied into the tree. This puts it in /tmp, pinned to the revision the
# notes in docs/reference/xiaomi-mi-ts.md were written against.
#
#   bash scripts/fetch_reference_mi_ts.sh            # pinned revision
#   bash scripts/fetch_reference_mi_ts.sh latest     # whatever the dev branch has now
set -euo pipefail

PINNED="62baff8bbacd7150523db77e7f21f86002b6e772"
REVISION="${1:-$PINNED}"
if [ "$REVISION" = "latest" ]; then
  REVISION="dev"
fi

DEST="/tmp/mi-reference.ts"
URL="https://raw.githubusercontent.com/vogler/free-games-claimer/${REVISION}/mi.ts"

echo "Fetching ${URL}"
if ! curl -fsSL "$URL" -o "$DEST"; then
  # Some sandboxes reach the GitHub API but not raw.githubusercontent.com.
  echo "Direct fetch failed, trying the GitHub API..." >&2
  if ! command -v gh >/dev/null 2>&1; then
    echo "No gh available either. Fetch it by hand:" >&2
    echo "  https://github.com/vogler/free-games-claimer/blob/${REVISION}/mi.ts" >&2
    exit 1
  fi
  gh api "repos/vogler/free-games-claimer/contents/mi.ts?ref=${REVISION}" \
    -H "Accept: application/vnd.github.raw" > "$DEST"
fi

echo "Saved $DEST ($(wc -l < "$DEST") lines, revision ${REVISION})"
echo "Try: grep -n 'tokens/\|loyalty/\|buy.mi.com' $DEST"
