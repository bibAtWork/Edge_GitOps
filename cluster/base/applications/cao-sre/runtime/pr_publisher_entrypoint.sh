#!/bin/sh
set -eu
if [ ! -f /handoff/incident-id ]; then exit 0; fi
export GH_PROMPT_DISABLED=1
gh auth setup-git --hostname github.com
python3 /config/pr_publish.py
