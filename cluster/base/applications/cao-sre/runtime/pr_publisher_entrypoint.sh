#!/bin/sh
set -eu
if [ ! -f /handoff/incident-id ]; then exit 0; fi
export GH_PROMPT_DISABLED=1
# With a GitHub App mounted, its one-hour token replaces GH_TOKEN. Each credentialed stage
# fetches its own. Without the app this prints nothing.
app_token=$(python3 /config/github_app.py bibAtWork/Edge_GitOps bibAtWork/real-estate-screener)
if [ -n "$app_token" ]; then export GH_TOKEN="$app_token"; fi
gh auth setup-git --hostname github.com
python3 /config/pr_publish.py
