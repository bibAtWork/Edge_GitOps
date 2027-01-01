#!/bin/sh
set -eu
export GH_PROMPT_DISABLED=1
# With a GitHub App mounted, its one-hour token replaces GH_TOKEN. Each credentialed stage
# fetches its own. Without the app this prints nothing.
app_token=$(python3 /config/github_app.py bibAtWork/Edge_GitOps bibAtWork/real-estate-screener)
if [ -n "$app_token" ]; then export GH_TOKEN="$app_token"; fi
python3 /config/pr_ready.py
if [ ! -f /handoff/incident-id ]; then exit 0; fi
incident_id=$(cat /handoff/incident-id)
python3 /config/pr_queue.py --attempt "$incident_id"
case "$incident_id" in
  screener-*) repo=bibAtWork/real-estate-screener; base=main ;;
  infra-*) repo=bibAtWork/Edge_GitOps; base=ops/talos_linux ;;
  *) echo 'Unsupported incident' >&2; exit 1 ;;
esac
gh auth setup-git --hostname github.com
gh repo clone "$repo" /pristine/repo -- --branch "$base" --single-branch
mkdir -p /workspace/source
tar -C /pristine/repo --exclude=.git -cf - . | tar -C /workspace/source -xf -
