#!/usr/bin/env bash
# Daily LegAide congressional roster sync from Raiden launchd (09:00 ET / 14:00 UTC).
#
# Replaces the former GitHub Actions cron in `.github/workflows/legaide-roster-sync.yml`.
# Runs in an ephemeral full-history clone so `/Users/br/code/work/congress-legislators`
# is never dirtied, tests `roster_sync.py`, merges `unitedstates/congress-legislators`
# `main`, runs the committee scraper + addendum prune, opens/updates a pull request on
# `LegAide-AI/congress-legislators`, and merges only when `merge_blockers` is empty.

set -euo pipefail
umask 077

export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"

readonly REAL_HOME="${LEGAIDE_ROSTER_HOME:-/Users/$(id -un)}"
readonly STATE_DIR="${LEGAIDE_ROSTER_STATE_DIR:-${REAL_HOME}/.local/state/agents/congress-roster-sync}"
readonly LOCK_FILE="${STATE_DIR}/run.lock"
readonly REPO_SLUG="LegAide-AI/congress-legislators"

export HOME="$REAL_HOME"
unset XDG_CONFIG_HOME XDG_CACHE_HOME XDG_DATA_HOME GH_CONFIG_DIR
export UV_PYTHON="3.14"
export GH_REPO="$REPO_SLUG"
export GIT_TERMINAL_PROMPT=0

mkdir -p "$STATE_DIR"

PYTHON_BIN="$(uv python find --managed-python --no-python-downloads --no-project --resolve-links 3.14 2>/dev/null || command -v python3)"

exec 9>"$LOCK_FILE"
if ! "$PYTHON_BIN" -c 'import fcntl; fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)' 2>/dev/null; then
  echo "$(date -u +%FT%TZ) Another congress-roster-sync run is active; skipping." >&2
  exit 0
fi

WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/congress-roster-sync.XXXXXX")"
cleanup() {
  rm -rf "$WORK_DIR"
}
trap cleanup EXIT

echo "$(date -u +%FT%TZ) Starting daily congress-legislators roster sync..."
CLONE_DIR="${WORK_DIR}/repo"
git clone --quiet --branch main "https://github.com/${REPO_SLUG}.git" "$CLONE_DIR" 9>&-
cd "$CLONE_DIR"

# 1. Test the sync script before running upstream scraper code.
GIT_AUTHOR_NAME=test \
GIT_AUTHOR_EMAIL=test@example.com \
GIT_COMMITTER_NAME=test \
GIT_COMMITTER_EMAIL=test@example.com \
  uv run --no-project --with pytest --with pyyaml pytest -q -p no:cacheprovider .github/legaide 9>&-

# 2. Merge upstream, scrape committees, and prune addendum.
git config user.name "legaide-raiden-roster-sync"
git config user.email "ops@legaide.ai"
git remote add upstream https://github.com/unitedstates/congress-legislators.git
git fetch --quiet upstream main 9>&-

BODY_FILE="${WORK_DIR}/body.md"
REPORT_FILE="${WORK_DIR}/report.json"
SCRAPER_HOME="${WORK_DIR}/scraper-home"
mkdir -p "$SCRAPER_HOME"
env -u GH_TOKEN -u GITHUB_TOKEN \
  HOME="$SCRAPER_HOME" \
  UV_CACHE_DIR="${REAL_HOME}/.cache/uv" \
  UV_PYTHON_INSTALL_DIR="${REAL_HOME}/.local/share/uv/python" \
  uv run --no-project --with pyyaml python .github/legaide/roster_sync.py \
    --body-file "$BODY_FILE" > "$REPORT_FILE" 9>&-

CHANGED="$(jq -r .changed "$REPORT_FILE")"
SYNC_DATE="$(TZ=America/New_York date +%F)"
cp "$REPORT_FILE" "${STATE_DIR}/last-report.json"

if [[ "$CHANGED" == "false" ]]; then
  echo "$(date -u +%FT%TZ) Nothing needed changing. Upstream, the scraper, and the addendum are all current; no pull request opened."
  exit 0
fi

# 3. Open or update the sync pull request.
BRANCH="legaide/roster-sync-${SYNC_DATE}"
TITLE="Sync congress-legislators with upstream (${SYNC_DATE})"
gh auth setup-git 9>&-
git add -u
git diff --cached --quiet || git -c core.hooksPath=/dev/null commit --quiet -m "$TITLE"
git -c core.hooksPath=/dev/null push --force origin "HEAD:refs/heads/${BRANCH}" 9>&-

existing="$(gh pr list --repo "$REPO_SLUG" --head "$BRANCH" --base main --state open --json number --jq '.[0].number // empty' 9>&-)"
if [[ -n "$existing" ]]; then
  gh pr edit "$existing" --repo "$REPO_SLUG" --title "$TITLE" --body-file "$BODY_FILE" 9>&-
  URL="$(gh pr view "$existing" --repo "$REPO_SLUG" --json url --jq .url 9>&-)"
else
  URL="$(gh pr create --repo "$REPO_SLUG" --base main --head "$BRANCH" --title "$TITLE" --body-file "$BODY_FILE" 9>&-)"
fi
HEAD_SHA="$(git rev-parse HEAD)"
echo "$(date -u +%FT%TZ) Sync pull request: ${URL} (head=${HEAD_SHA})"

# 4. Merge automatically only when upstream-only (merge_blockers is empty) and all 5 checks match.
BLOCKERS="$(jq -r '.merge_blockers | length' "$REPORT_FILE")"
if [[ "$BLOCKERS" != "0" ]]; then
  jq -r '.merge_blockers[]' "$REPORT_FILE"
  echo "$(date -u +%FT%TZ) Not upstream-only; pull request waits for review: ${URL}"
  exit 0
fi

pr_json="$(gh pr view "$URL" --repo "$REPO_SLUG" --json state,baseRefName,headRefName,headRefOid,files 9>&-)"
expected_files="$(git diff --name-only origin/main HEAD | sort | jq -R . | jq -sc .)"
actual_files="$(jq -c '[.files[].path] | sort' <<<"$pr_json")"
check_field() {
  if [[ "$2" != "$3" ]]; then
    echo "error: $1 is $2, expected $3; not merging ${URL}" >&2
    exit 1
  fi
}
check_field state "$(jq -r .state <<<"$pr_json")" OPEN
check_field base "$(jq -r .baseRefName <<<"$pr_json")" main
check_field branch "$(jq -r .headRefName <<<"$pr_json")" "$BRANCH"
check_field "head commit" "$(jq -r .headRefOid <<<"$pr_json")" "$HEAD_SHA"
check_field "changed files" "$actual_files" "$expected_files"

gh pr merge "$URL" --repo "$REPO_SLUG" --merge --match-head-commit "$HEAD_SHA" 9>&-
echo "$(date -u +%FT%TZ) Merged upstream-only sync: ${URL}"
