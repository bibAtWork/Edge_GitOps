"""Validate both crew artifacts and allow one bounded repair per stage."""

import json
import os
import time
from pathlib import Path

from screener_context import validate_handoff

ROOT = Path(os.environ.get("CAO_CREW_ROOT", "/home/cao"))
MAX_EVIDENCE_AGE = 30 * 60
REPAIR_TIMEOUT = 120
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
    previous = outcome(incident_id, stage, root)
    if previous.get("status") == "failed":
        raise HandoffError(previous["reason"])
    if previous.get("status") != "repairing":
        remaining = min(timeout, int(deadline - time.monotonic()))
        if remaining <= 0:
            raise HandoffError("runtime_limit")
        step("codex", profile, prompt + instructions, recovery="idempotent",
             step_id=stage, timeout=remaining)
    try:
        handoff = checked_handoff(incident_id, stage, root)
    except HandoffError as exc:
        try:
            validate_packet(packet_path, incident_id, max_age_seconds=MAX_EVIDENCE_AGE)
        except (OSError, ValueError, TypeError, KeyError) as stale:
            record(incident_id, stage, "failed", "evidence_expired_before_repair", root)
            raise HandoffError("evidence_expired_before_repair") from stale
        remaining = min(REPAIR_TIMEOUT, int(deadline - time.monotonic()))
        if remaining <= 0:
            record(incident_id, stage, "failed", "runtime_limit_before_repair", root)
            raise HandoffError("runtime_limit_before_repair") from exc
        record(incident_id, stage, "repairing", str(exc), root)
        try:
            step("codex", profile, f"The prior turn left incomplete artifacts ({exc}). "
                 + prompt + instructions, recovery="idempotent",
                 step_id=f"{stage}-artifact-repair", timeout=remaining)
            handoff = checked_handoff(incident_id, stage, root)
        except HandoffError as failed:
            record(incident_id, stage, "failed", str(failed), root)
            raise
    record(incident_id, stage, "validated", root=root)
    return handoff
