#!/bin/sh
set -eu
export GH_PROMPT_DISABLED=1
python3 /config/pr_merge.py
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
