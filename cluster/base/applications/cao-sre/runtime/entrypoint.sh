#!/bin/sh
set -eu

mkdir -p /home/cao/reports /home/cao/handoffs /home/cao/incidents
mkdir -p /home/cao/crew-queue
mkdir -p /home/cao/pr-state
mkdir -p /home/cao/fredy-review /home/cao/fredy-published
mkdir -p /home/cao/.codex
mkdir -p /home/cao/.config/opencode
mkdir -p /home/cao/.aws/cli-agent-orchestrator/workflows
mkdir -p /home/cao/.aws/cli-agent-orchestrator/flows
cp /config/opencode.json /home/cao/.config/opencode/opencode.json
cp /config/codex-sre.config.toml /home/cao/.codex/sre_observer.config.toml
chmod 0600 /home/cao/.codex/sre_observer.config.toml
python3 /config/render_profiles.py
# CAO refuses to replace a copy that an older release left on the state volume without
# recording its source, and that stops the start-up. The installs below recreate both.
for profile in /home/cao/agent-profiles/*.md retrospector.md; do
  rm -f "/home/cao/.aws/cli-agent-orchestrator/agent-context/$(basename "$profile")" \
    "/home/cao/.aws/opencode/agents/$(basename "$profile")"
done
cao install /home/cao/agent-profiles/screener-triage.md
cao install /home/cao/agent-profiles/screener-rca.md
cao install /home/cao/agent-profiles/screener-triage-codex.md
cao install /home/cao/agent-profiles/screener-rca-codex.md
cao install /home/cao/agent-profiles/infra-triage.md
cao install /home/cao/agent-profiles/infra-rca.md
cao install /home/cao/agent-profiles/infra-triage-codex.md
cao install /home/cao/agent-profiles/infra-rca-codex.md
cao install /home/cao/agent-profiles/fredy-review-codex.md
cao install retrospector --provider opencode_cli
install -m 0644 /config/screener_crew.py /home/cao/.aws/cli-agent-orchestrator/workflows/screener_crew.py
install -m 0644 /config/infra_crew.py /home/cao/.aws/cli-agent-orchestrator/workflows/infra_crew.py
install -m 0644 /config/lesson_consolidation.py /home/cao/.aws/cli-agent-orchestrator/workflows/lesson_consolidation.py
install -m 0644 /config/screener-monitor.md /home/cao/.aws/cli-agent-orchestrator/flows/screener-monitor.md
install -m 0644 /config/infra-monitor.md /home/cao/.aws/cli-agent-orchestrator/flows/infra-monitor.md
install -m 0644 /config/fredy-review.md /home/cao/.aws/cli-agent-orchestrator/flows/fredy-review.md
install -m 0644 /config/screener-crew-controller.md /home/cao/.aws/cli-agent-orchestrator/flows/screener-crew-controller.md
# An investigation gets only the lessons approved on the lessons dashboard, added by
# the crew workflow. CAO's v2 injection would add every stored lesson unasked.
cao config set memory.injection.mode v1 >/dev/null
# The maintainer turned CAO's workflow approval off: the crew scripts reach the pod
# through reviewed pull requests. Without this CAO refuses to run them.
cao config set workflow.require_approval false >/dev/null
python3 /config/metrics.py &
metrics_pid=$!
python3 /config/terminal_log_retention.py &
retention_pid=$!
python3 /config/alert_webhook.py &
alert_pid=$!
cao-server --host 0.0.0.0 --port 9889 &
server_pid=$!
trap 'kill "$server_pid" "$metrics_pid" "$retention_pid" "$alert_pid" 2>/dev/null || true; wait "$server_pid" "$metrics_pid" "$retention_pid" "$alert_pid" 2>/dev/null || true' EXIT INT TERM

attempt=0
until cao schedule list >/dev/null 2>&1; do
  attempt=$((attempt + 1))
  if [ "$attempt" -ge 30 ]; then
    echo 'CAO server did not become ready' >&2
    exit 1
  fi
  sleep 2
done
cao workflow validate /home/cao/.aws/cli-agent-orchestrator/workflows/screener_crew.py
cao workflow validate /home/cao/.aws/cli-agent-orchestrator/workflows/infra_crew.py
cao workflow validate /home/cao/.aws/cli-agent-orchestrator/workflows/lesson_consolidation.py
cao schedule remove screener-monitor >/dev/null 2>&1 || true
cao schedule add /home/cao/.aws/cli-agent-orchestrator/flows/screener-monitor.md
cao schedule remove infra-monitor >/dev/null 2>&1 || true
cao schedule add /home/cao/.aws/cli-agent-orchestrator/flows/infra-monitor.md
cao schedule remove fredy-review >/dev/null 2>&1 || true
cao schedule add /home/cao/.aws/cli-agent-orchestrator/flows/fredy-review.md
cao schedule remove screener-crew-controller >/dev/null 2>&1 || true
cao schedule add /home/cao/.aws/cli-agent-orchestrator/flows/screener-crew-controller.md
wait "$server_pid"
