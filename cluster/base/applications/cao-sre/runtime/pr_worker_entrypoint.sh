#!/bin/sh
# Uncredentialed authoring stage. This container receives no GitHub token.
set -eu
if [ ! -f /handoff/incident-id ]; then exit 0; fi
incident_id=$(cat /handoff/incident-id)
mkdir -p /home/cao/.config/opencode /workspace
cao install /config/screener-pr-draft.md
cd /workspace/source
cao-server --host 127.0.0.1 --port 9889 &
server_pid=$!
trap 'kill "$server_pid" 2>/dev/null || true' EXIT INT TERM
attempt=0
until cao profile list >/dev/null 2>&1 && cao session list >/dev/null 2>&1; do
  attempt=$((attempt + 1))
  if [ "$attempt" -ge 30 ]; then echo 'PR author CAO server unavailable' >&2; exit 1; fi
  sleep 2
done
cao launch --agents screener-pr-draft --provider codex \
  --session-name "pr-$incident_id" --headless --auto-approve --async \
  --working-directory /workspace/source \
  "Review /handoff/rca.json and /handoff/rca-report.md for $incident_id. Follow the profile. Write only a focused code patch and /workspace/agent-result.json; do not use GitHub commands."
deadline=$(($(date +%s) + 960))
while [ "$(date +%s)" -lt "$deadline" ]; do
  status=$(cao session status "cao-pr-$incident_id" 2>&1 || true)
  case "$status" in
    *"Status:   completed"*) exit 0 ;;
    *"Status:   error"*|*"Status:   failed"*) printf '%s\n' "$status" >&2; exit 1 ;;
  esac
  sleep 10
done
echo 'PR author timed out' >&2
exit 124
