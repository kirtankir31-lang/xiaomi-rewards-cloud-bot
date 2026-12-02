#!/usr/bin/env bash
set -Eeuo pipefail

STATE_FILE="\${MANAGER_STATE_FILE:-data/multi_account_state.json}"
BRANCH="\${MANAGER_STATE_BRANCH:-main}"

git config user.name "github-actions[bot]"
git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
git add -- "$STATE_FILE"

if git diff --cached --quiet; then
  echo "No manager-state changes to commit."
  exit 0
fi

git commit -m "Update Xiaomi multi-account manager state"

# A queued or long-running job can lose a race with a newer main commit.
# Always refresh, rebase, and retry without ever force-pushing.
for attempt in 1 2 3; do
  git fetch --no-tags origin "+refs/heads/\${BRANCH}:refs/remotes/origin/\${BRANCH}"

  if ! git rebase "origin/\${BRANCH}"; then
    git rebase --abort || true
    echo "State rebase conflicted with a newer \${BRANCH} commit; refusing to overwrite remote state." >&2
    exit 1
  fi

  if git push origin "HEAD:refs/heads/\${BRANCH}"; then
    echo "Manager state persisted to \${BRANCH}."
    exit 0
  fi

  if [[ "$attempt" -eq 3 ]]; then
    echo "State push was rejected after three fetch/rebase attempts." >&2
    exit 1
  fi

  echo "State push raced with another \${BRANCH} update; refreshing and retrying."
done

echo "Manager-state persistence stopped unexpectedly." >&2
exit 1
