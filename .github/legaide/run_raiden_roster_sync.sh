#!/usr/bin/env bash
# Daily LegAide congressional roster sync from Raiden launchd (09:00 ET / 14:00 UTC).
#
# Replaces the former GitHub Actions cron in `.github/workflows/legaide-roster-sync.yml`.
# Runs in an ephemeral full-history clone so `/Users/br/code/work/congress-legislators`
# is never dirtied, tests `roster_sync.py`, merges `unitedstates/congress-legislators`
# `main`, runs the committee scraper + addendum prune, opens/updates a pull request on
# `LegAide-AI/congress-legislators`, and merges only when `merge_blockers` is empty.
#
# A run that fails, or that leaves its pull request waiting for a person, reports once as an issue (or a comment on
# the open one) in `LegAide-AI/catalog`, the private repository where Raiden's catalog job already reports. A quiet or
# merged run reports nothing.

set -euo pipefail
umask 077

export PATH="${LEGAIDE_ROSTER_PATH_PREFIX:+${LEGAIDE_ROSTER_PATH_PREFIX}:}/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"

readonly REAL_HOME="${LEGAIDE_ROSTER_HOME:-/Users/$(id -un)}"
readonly STATE_DIR="${LEGAIDE_ROSTER_STATE_DIR:-${REAL_HOME}/.local/state/agents/congress-roster-sync}"
readonly LOCK_FILE="${STATE_DIR}/run.lock"
readonly REPO_SLUG="LegAide-AI/congress-legislators"
readonly ALERT_REPO="LegAide-AI/catalog"
readonly ALERT_LABEL="congress-roster-sync"

export HOME="$REAL_HOME"
unset XDG_CONFIG_HOME XDG_CACHE_HOME XDG_DATA_HOME GH_CONFIG_DIR
export UV_PYTHON="3.14"
export GH_REPO="$REPO_SLUG"
export GIT_TERMINAL_PROMPT=0

STEP="starting"
DETAIL=""
URL=""
WAITING=false
WORK_DIR=""

# Report this run on the open alert issue, or open one.
send_alert() {
  local body="$1" open_issue
  gh label create "$ALERT_LABEL" --repo "$ALERT_REPO" --color B60205 \
    --description "Daily Congress roster sync failed or waits for review" >/dev/null 2>&1 9>&- || true
  open_issue="$(gh issue list --repo "$ALERT_REPO" --label "$ALERT_LABEL" --state open --json number --jq '.[0].number // empty' 9>&-)" || return 1
  if [[ -n "$open_issue" ]]; then
    gh issue comment "$open_issue" --repo "$ALERT_REPO" --body "$body" 9>&-
  else
    gh issue create --repo "$ALERT_REPO" --label "$ALERT_LABEL" \
      --title "Congress roster sync needs attention" --body "$body" 9>&-
  fi
}

failed_message() {
  echo "The daily Congress roster sync failed on Raiden on $(TZ=America/New_York date +%F) while ${STEP}. The app keeps the roster from the last merged sync until this is fixed."
  [[ -z "$DETAIL" ]] || printf '\nError: %s\n' "$DETAIL"
  [[ -z "$URL" ]] || printf '\nPull request: %s\n' "$URL"
  printf '\nLog on Raiden: ~/.local/state/logs/congress-roster-sync.err.log\n'
}

waiting_message() {
  echo "The daily Congress roster sync is waiting for a person to review and merge ${URL}. The app keeps the roster from the last merged sync until then."
  jq -r '
    "\nWhy it is waiting (\(.merge_blockers | length)):",
    (.merge_blockers[:5][] | "- " + .),
    (if (.merge_blockers | length) > 5 then "- and \((.merge_blockers | length) - 5) more, listed in the pull request" else empty end),
    (if (.members_without_bioguide | length) > 0 then
      "\nMembers without a Bioguide ID, whom the app skips (\(.members_without_bioguide | length)): " + (.members_without_bioguide | join(", "))
    else empty end)' "$REPORT_FILE"
}

# The only place a run reports, so it reports at most once however it ends.
on_exit() {
  local status=$? message=""
  trap - EXIT
  if [[ "$status" != "0" ]]; then
    message="$(failed_message)"
  elif [[ "$WAITING" == "true" ]]; then
    message="$(waiting_message)" || message="The daily Congress roster sync is waiting for a person to review and merge ${URL}."
  fi
  if [[ -n "$message" ]] && ! send_alert "$message"; then
    printf '%s Could not report this run on %s. It said:\n%s\n' "$(date -u +%FT%TZ)" "$ALERT_REPO" "$message" >&2
    [[ "$status" != "0" ]] || status=1
  fi
  [[ -z "$WORK_DIR" ]] || rm -rf "$WORK_DIR"
  exit "$status"
}
trap on_exit EXIT

mkdir -p "$STATE_DIR"

STEP="taking the run lock"
PYTHON_BIN="$(uv python find --managed-python --no-python-downloads --no-project --resolve-links 3.14 2>/dev/null || command -v python3)"

exec 9>"$LOCK_FILE"
# The helper says which of the two happened. Anything else, whatever its exit status, is a broken helper to report.
lock_status=0
lock_result="$("$PYTHON_BIN" -c '
import fcntl
try:
    fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)
    print("locked")
except BlockingIOError:
    print("held")
' 2>&1)" || lock_status=$?
if [[ "$lock_status $lock_result" == "0 held" ]]; then
  echo "$(date -u +%FT%TZ) Another congress-roster-sync run is active; skipping." >&2
  exit 0
elif [[ "$lock_status $lock_result" != "0 locked" ]]; then
  printf '%s\n' "$lock_result" >&2
  DETAIL="the lock helper exited ${lock_status}: $(tail -n 1 <<<"$lock_result" | cut -c1-400)"
  exit 1
fi

WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/congress-roster-sync.XXXXXX")"

echo "$(date -u +%FT%TZ) Starting daily congress-legislators roster sync..."
STEP="cloning the repository"
CLONE_DIR="${WORK_DIR}/repo"
git clone --quiet --branch main "https://github.com/${REPO_SLUG}.git" "$CLONE_DIR" 9>&-
cd "$CLONE_DIR"

# 1. Test the sync script before running upstream scraper code.
STEP="testing the sync script"
GIT_AUTHOR_NAME=test \
GIT_AUTHOR_EMAIL=test@example.com \
GIT_COMMITTER_NAME=test \
GIT_COMMITTER_EMAIL=test@example.com \
  uv run --no-project --with pytest --with pyyaml pytest -q -p no:cacheprovider .github/legaide 9>&-

# 2. Merge upstream, scrape committees, and prune addendum.
STEP="merging upstream and scraping committees"
git config user.name "legaide-raiden-roster-sync"
git config user.email "ops@legaide.ai"
git remote add upstream https://github.com/unitedstates/congress-legislators.git
git fetch --quiet upstream main 9>&-

BODY_FILE="${WORK_DIR}/body.md"
REPORT_FILE="${WORK_DIR}/report.json"
ERROR_FILE="${WORK_DIR}/sync-error.txt"
SCRAPER_HOME="${WORK_DIR}/scraper-home"
mkdir -p "$SCRAPER_HOME"
sync_status=0
env -u GH_TOKEN -u GITHUB_TOKEN \
  HOME="$SCRAPER_HOME" \
  UV_CACHE_DIR="${REAL_HOME}/.cache/uv" \
  UV_PYTHON_INSTALL_DIR="${REAL_HOME}/.local/share/uv/python" \
  uv run --no-project --with pyyaml python .github/legaide/roster_sync.py \
    --body-file "$BODY_FILE" > "$REPORT_FILE" 2> "$ERROR_FILE" 9>&- || sync_status=$?
cat "$ERROR_FILE" >&2
if [[ "$sync_status" != "0" ]]; then
  DETAIL="$(tail -n 1 "$ERROR_FILE" | cut -c1-500)"
  exit "$sync_status"
fi

# jq counts a missing list as empty, which would read as permission to merge.
if ! jq -e '.merge_blockers | type == "array"' "$REPORT_FILE" >/dev/null; then
  DETAIL="the sync report has no merge_blockers list"
  echo "error: ${DETAIL}" >&2
  exit 1
fi

CHANGED="$(jq -r .changed "$REPORT_FILE")"
SYNC_DATE="$(TZ=America/New_York date +%F)"
cp "$REPORT_FILE" "${STATE_DIR}/last-report.json"

if [[ "$CHANGED" == "false" ]]; then
  echo "$(date -u +%FT%TZ) Nothing needed changing. Upstream, the scraper, and the addendum are all current; no pull request opened."
  exit 0
fi

# 3. Open or update the sync pull request.
STEP="opening the pull request"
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
  WAITING=true
  exit 0
fi

STEP="merging the pull request"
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
