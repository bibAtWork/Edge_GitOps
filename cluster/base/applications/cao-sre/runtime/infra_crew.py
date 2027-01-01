"""Read-only infrastructure triage and RCA with native CAO feedback."""

import re
import sys
import time

from cao_workflow import emit_output, get_inputs, step

sys.path.insert(0, "/config")
from infra_context import validate_packet
from crew_handoff import RETROSPECT_TIMEOUT, RUN_DEADLINE, paths, run_stage
from native_learning import report_outcome
from lessons import retrospect_brief
from recovery import register

INPUTS = {"incident_id": {"type": "string", "required": True},
          "packet_path": {"type": "string", "required": True}}
deadline = time.monotonic() + RUN_DEADLINE
inputs = get_inputs()
incident_id, packet_path = inputs["incident_id"], inputs["packet_path"]
if not re.fullmatch(r"infra-[0-9]{8}T[0-9]{6}Z-[a-f0-9]{8}", incident_id):
    raise ValueError("Invalid infrastructure incident ID")
validate_packet(packet_path, incident_id)
triage, _ = paths(incident_id, "triage")
rca_path, _ = paths(incident_id, "rca")

run_stage(step, "infra-triage-codex",
          f"Investigate incident {incident_id}. Read and validate {packet_path}. "
          "Use the triggering values, failed steps and normalized error evidence when present. "
          "Do not change production or open a PR.",
          incident_id, "triage", packet_path, validate_packet, 420, deadline)
rca = run_stage(step, "infra-rca-codex",
                f"Inspect the original packet {packet_path} and validated handoff {triage}. "
                "Distinguish the failed dependency from correlated control-plane timing. "
                "Do not change production or open a PR.",
                incident_id, "rca", packet_path, validate_packet, 600, deadline)
register(packet_path, rca_path, incident_id)
report_outcome(incident_id, rca, workflow_name="infra_crew", agent_profile="infra-rca-codex")
remaining = min(RETROSPECT_TIMEOUT, int(deadline - time.monotonic()))
if remaining > 0:
    step("opencode_cli", "retrospector",
         f"Review native CAO outcomes for session {incident_id}, workflow infra_crew, "
         "agent infra-rca-codex. Store at most one reusable, evidence-based lesson if it "
         "changes future investigation methods; otherwise store none. Do not read "
         "incident files, logs, secrets, or production resources."
         + retrospect_brief("infra-rca-codex", incident_id),
         recovery="idempotent", step_id="retrospect", timeout=remaining)
emit_output({"incident_id": incident_id, "triage_handoff": str(triage),
             "rca_handoff": str(rca_path), "pr_stage": "requires_operator"})
