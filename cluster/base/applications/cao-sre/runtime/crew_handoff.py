"""Validate both crew artifacts and allow one bounded repair per stage."""

import json
import os
import time
from pathlib import Path

from lessons import prompt_block
from screener_context import validate_handoff

ROOT = Path(os.environ.get("CAO_CREW_ROOT", "/home/cao"))
MAX_EVIDENCE_AGE = 30 * 60
REPAIR_TIMEOUT = 180
RETROSPECT_TIMEOUT = 180
RUN_DEADLINE = 20 * 60


class HandoffError(ValueError):
    pass


def paths(incident_id, stage, root=None):
    root = root or ROOT
    stem = incident_id + ("-rca" if stage == "rca" else "")
    return root / "handoffs" / f"{stem}.json", root / "reports" / f"{stem}.md"


def checked_handoff(incident_id, stage, root=None):
    path, report = paths(incident_id, stage, root)
    if not path.is_file():
        raise HandoffError("missing_handoff")
    try:
        handoff = validate_handoff(path)
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        raise HandoffError("invalid_handoff") from exc
    if handoff["incident_id"] != incident_id or handoff["stage"] != stage:
        raise HandoffError("handoff_identity_mismatch")
    if stage == "rca":
        scope = "cluster" if incident_id.startswith("infra-") else "application"
        if (handoff.get("scope") != scope or type(handoff.get("root_cause_confirmed")) is not bool
                or type(handoff.get("pr_candidate")) is not bool):
            raise HandoffError("invalid_rca_fields")
        if handoff["pr_candidate"]:
            if handoff["status"].strip().casefold() != "active":
                raise HandoffError("inactive_pr_candidate")
            change = handoff.get("proposed_change")
            if (not handoff["root_cause_confirmed"] or not isinstance(change, str)
                    or len(change.strip()) < 20):
                raise HandoffError("invalid_rca_proposal")
    if handoff["report_path"] != str(report):
        raise HandoffError("report_path_mismatch")
    if not report.is_file() or report.stat().st_size == 0:
        raise HandoffError("missing_report")
    if path.is_symlink() or report.is_symlink():
        raise HandoffError("nonregular_artifact")
    return handoff


def state_path(incident_id, stage, root=None):
    path, _ = paths(incident_id, stage, root)
    return path.with_suffix(".validation.json")


def outcome(incident_id, stage, root=None):
    try:
        return json.loads(state_path(incident_id, stage, root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def record(incident_id, stage, status, reason=None, root=None):
    target = state_path(incident_id, stage, root)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_suffix(".tmp")
    temp.write_text(json.dumps({"status": status, "reason": reason}) + "\n", encoding="utf-8")
    os.replace(temp, target)


def run_stage(step, profile, prompt, incident_id, stage, packet_path, validate_packet,
              timeout, deadline, root=None):
    path, report = paths(incident_id, stage, root)
    instructions = (f" Write the version 1 handoff to {path} and the nonempty report to {report}. "
                    f"Use stage {stage}, the exact incident ID and report path. "
                    "Run the handoff validator and verify both artifacts before ending.")
    if stage == "rca":
        instructions += (" Use status active only for a confirmed, ongoing issue. "
                         "Only active issues qualify for pr_candidate=true.")
    previous = outcome(incident_id, stage, root)
    if previous.get("status") == "failed":
        raise HandoffError(previous["reason"])
    if previous.get("status") != "repairing":
        remaining = min(timeout, int(deadline - time.monotonic()))
        if remaining <= 0:
            raise HandoffError("runtime_limit")
        hints = prompt_block(profile, incident_id, stage, home=root or ROOT)
        step("codex", profile, prompt + instructions + hints, recovery="idempotent",
             step_id=stage, timeout=remaining)
    try:
        handoff = checked_handoff(incident_id, stage, root)
    except HandoffError as exc:
        try:
            validate_packet(packet_path, incident_id, max_age_seconds=MAX_EVIDENCE_AGE)
        except OSError as missing:
            record(incident_id, stage, "failed", "evidence_unavailable_before_repair", root)
            raise HandoffError("evidence_unavailable_before_repair") from missing
        except (ValueError, TypeError, KeyError) as stale:
            record(incident_id, stage, "failed", "evidence_expired_before_repair", root)
            raise HandoffError("evidence_expired_before_repair") from stale
        remaining = min(REPAIR_TIMEOUT, int(deadline - time.monotonic()))
        if remaining <= 0:
            record(incident_id, stage, "failed", "runtime_limit_before_repair", root)
            raise HandoffError("runtime_limit_before_repair") from exc
        record(incident_id, stage, "repairing", str(exc), root)
        try:
            # Repair the files from the original evidence within the remaining
            # budget. Repeating the investigation prompt can consume the whole turn.
            repair = (f"Repair {stage} artifacts for {incident_id} ({exc}). "
                      f"Use only the validated evidence at {packet_path} and existing incident files. "
                      "Do not start a new investigation, change production or open a PR. "
                      "Write both files now. Include schema_version=1, incident_id, stage, status, "
                      "summary, hypotheses and recommended_checks arrays, and report_path. ")
            if stage == "rca":
                triage, _ = paths(incident_id, "triage", root)
                scope = "cluster" if incident_id.startswith("infra-") else "application"
                repair += (f"Use the validated triage at {triage}. Include scope={scope}, "
                           "boolean root_cause_confirmed and pr_candidate. If uncertain, "
                           "set both false and describe missing evidence. A candidate needs "
                           "a concrete proposed_change and a supported hypothesis. ")
            repair += instructions + f" Run python3 /config/screener_context.py --validate-handoff {path}."
            step("codex", profile, repair, recovery="idempotent",
                 step_id=f"{stage}-artifact-repair", timeout=remaining)
            handoff = checked_handoff(incident_id, stage, root)
        except HandoffError as failed:
            record(incident_id, stage, "failed", str(failed), root)
            raise
    record(incident_id, stage, "validated", root=root)
    return handoff
