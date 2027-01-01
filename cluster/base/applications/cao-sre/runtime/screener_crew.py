"""Durable CAO triage -> RCA workflow."""

import re
import sys
import time

from cao_workflow import emit_output, get_inputs, step

sys.path.insert(0, "/config")
from crew_handoff import RETROSPECT_TIMEOUT, RUN_DEADLINE, paths, run_stage
from screener_context import validate_packet
from native_learning import report_outcome
from lessons import retrospect_brief
from recovery import register

INPUTS = {
    "incident_id": {"type": "string", "required": True},
    "packet_path": {"type": "string", "required": True},
}

deadline = time.monotonic() + RUN_DEADLINE
inputs = get_inputs()
incident_id = inputs["incident_id"]
if not re.fullmatch(r"screener-[0-9]{8}T[0-9]{6}Z-[a-f0-9]{8}", incident_id):
    raise ValueError("Scheduled incident ID is invalid")
packet_path = inputs["packet_path"]
validate_packet(packet_path, incident_id)

triage_path, _ = paths(incident_id, "triage")
rca_path, _ = paths(incident_id, "rca")

run_stage(step, "screener-triage-codex",
          f"Investigate incident {incident_id}. Read the packet at {packet_path}. "
          "If present, interpret rental_pdf_failure against the specific edition and parser version. "
          "Do not modify production or open a PR.",
          incident_id, "triage", packet_path, validate_packet, 420, deadline)
rca = run_stage(step, "screener-rca-codex",
                f"Validate and investigate triage handoff {triage_path} and original packet {packet_path}. "
                "If evidence does not establish a root cause, say so. "
                "Do not modify production or open a PR.",
                incident_id, "rca", packet_path, validate_packet, 600, deadline)
register(packet_path, rca_path, incident_id)
report_outcome(incident_id, rca, agent_profile="screener-rca-codex")
remaining = min(RETROSPECT_TIMEOUT, int(deadline - time.monotonic()))
if remaining > 0:
    step("opencode_cli", "retrospector",
         f"Review native CAO outcomes for session {incident_id}, workflow screener_crew, "
         "agent screener-rca-codex. Store at most one reusable, evidence-based lesson for "
         "screener-rca-codex if it changes future investigation methods; otherwise store none. "
         "Do not claim that a proposed fix worked before later recovery observations. "
         "Do not read incident files, logs, secrets, or production resources."
         + retrospect_brief("screener-rca-codex", incident_id),
         recovery="idempotent", step_id="retrospect", timeout=remaining)
emit_output({"incident_id": incident_id, "triage_handoff": str(triage_path),
             "rca_handoff": str(rca_path), "pr_stage": "requires_operator"})
