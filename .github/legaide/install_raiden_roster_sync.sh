#!/usr/bin/env bash
# Install, inspect, or remove the Raiden daily congressional roster sync LaunchAgent.
set -euo pipefail

readonly LABEL="ai.legaide.congress-roster-sync"
readonly SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
readonly REPO_ROOT="$(cd -- "${SCRIPT_DIR}/../.." && pwd)"
readonly REAL_HOME="${LEGAIDE_ROSTER_HOME:-/Users/$(id -un)}"
readonly SOURCE_PLIST="${REPO_ROOT}/ops/launchd/${LABEL}.plist"
readonly TARGET_PLIST="${REAL_HOME}/Library/LaunchAgents/${LABEL}.plist"

case "${1:-status}" in
  install)
    mkdir -p "${REAL_HOME}/Library/LaunchAgents" \
      "${REAL_HOME}/.local/state/logs" \
      "${REAL_HOME}/.local/state/agents/congress-roster-sync"
    install -m 0644 "$SOURCE_PLIST" "$TARGET_PLIST"
    launchctl bootout "gui/$(id -u)" "$TARGET_PLIST" 2>/dev/null || true
    launchctl bootstrap "gui/$(id -u)" "$TARGET_PLIST"
    launchctl print "gui/$(id -u)/${LABEL}" | head -n 25
    ;;
  status)
    launchctl print "gui/$(id -u)/${LABEL}" | head -n 25
    ;;
  uninstall)
    launchctl bootout "gui/$(id -u)" "$TARGET_PLIST" 2>/dev/null || true
    rm -f "$TARGET_PLIST"
    ;;
  *)
    echo "Usage: $0 {install|status|uninstall}" >&2
    exit 2
    ;;
esac
