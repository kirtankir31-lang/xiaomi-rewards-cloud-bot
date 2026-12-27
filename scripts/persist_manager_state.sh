#!/usr/bin/env bash
set -Eeuo pipefail

STATE_FILE="${MANAGER_STATE_FILE:-data/multi_account_state.json}"
COMMIT_MESSAGE="${MANAGER_STATE_COMMIT_MESSAGE:-Update Xiaomi multi-account manager state}"
BRANCH="${MANAGER_STATE_BRANCH:-main}"

ASKPASS_SCRIPT=""
cleanup_askpass() {
  if [[ -n "$ASKPASS_SCRIPT" && -f "$ASKPASS_SCRIPT" ]]; then
    rm -f "$ASKPASS_SCRIPT"
  fi
}
trap cleanup_askpass EXIT

if [[ -n "${MANAGER_GIT_PUSH_TOKEN:-}" ]]; then
  ASKPASS_SCRIPT="$(mktemp)"
  chmod 700 "$ASKPASS_SCRIPT"
  cat > "$ASKPASS_SCRIPT" <<'EOF'
#!/usr/bin/env bash
case "${1:-}" in
  *Username*) echo "x-access-token" ;;
  *) printf '%s\n' "${MANAGER_GIT_PUSH_TOKEN}" ;;
esac
EOF
  export GIT_ASKPASS="$ASKPASS_SCRIPT"
  export GIT_TERMINAL_PROMPT=0
fi

git config user.name "github-actions[bot]"
git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
git add -- "$STATE_FILE"

if git diff --cached --quiet; then
  echo "No manager-state changes to commit."
  exit 0
fi

git commit -m "$COMMIT_MESSAGE"

# A queued or long-running job can lose a race with a newer main commit.
# Always refresh, rebase, and retry without ever force-pushing.
for attempt in 1 2 3; do
  git fetch --no-tags origin "+refs/heads/${BRANCH}:refs/remotes/origin/${BRANCH}"

  if ! git rebase "origin/${BRANCH}"; then
    git rebase --abort || true
    echo "State rebase conflicted with a newer ${BRANCH} commit; refusing to overwrite remote state." >&2
    exit 1
  fi

  if git push origin "HEAD:refs/heads/${BRANCH}"; then
    echo "Manager state persisted to ${BRANCH}."
    exit 0
  fi

  if [[ "$attempt" -eq 3 ]]; then
    echo "State push was rejected after three fetch/rebase attempts." >&2
    exit 1
  fi

  echo "State push raced with another ${BRANCH} update; refreshing and retrying."
done

echo "Manager-state persistence stopped unexpectedly." >&2
exit 1
