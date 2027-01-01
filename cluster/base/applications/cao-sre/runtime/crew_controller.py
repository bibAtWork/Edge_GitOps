#!/usr/bin/env python3
"""Reconcile scheduled SRE crew runs using CAO's durable workflow journal."""

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from consolidation import maybe_start
from crew_handoff import HandoffError, RUN_DEADLINE, checked_handoff, outcome
from lessons import hold_shared_notes
from screener_context import validate_packet as validate_screener_packet
from infra_context import validate_packet as validate_infra_packet
from recovery import flush_pending

# Preserve the existing screener validator hook used by controller tests.
validate_packet = validate_screener_packet

QUEUE = Path(os.environ.get("CAO_CREW_QUEUE", "/home/cao/crew-queue"))
TERMINAL_LOGS = Path("/home/cao/.aws/cli-agent-orchestrator/logs/terminal")
WORKFLOWS = {
    "screener": "/home/cao/.aws/cli-agent-orchestrator/workflows/screener_crew.py",
    "infra": "/home/cao/.aws/cli-agent-orchestrator/workflows/infra_crew.py",
}
MAX_ATTEMPTS = 3
TRANSIENT_DELAY = 5 * 60
QUOTA_DELAY = 5 * 60 * 60
MAX_RETRY_PACKET_AGE = 2 * 60 * 60
INCIDENT_PATTERN = re.compile(r"(screener|infra)-[0-9]{8}T[0-9]{6}Z-[a-f0-9]{8}\Z")


def packet_validator(incident_id):
    return validate_infra_packet if incident_id.startswith("infra-") else validate_packet


def save(path, document):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def enqueue(incident_id, packet_path):
    if not INCIDENT_PATTERN.fullmatch(incident_id):
        raise ValueError("Invalid scheduled incident ID")
    packet_validator(incident_id)(packet_path, incident_id, max_age_seconds=900)
    path = QUEUE / f"{incident_id}.json"
    if path.exists():
        return path
    save(path, {"incident_id": incident_id, "packet_path": str(packet_path),
                "state": "queued", "attempts": 0, "run_id": None,
                "require_handoff_validation": True,
                "next_retry_at": 0, "created_at": int(time.time())})
    return path


def command(*args, timeout=30):
    return subprocess.run(("cao", *args), text=True, capture_output=True,
                          timeout=timeout, check=False)


def run_status(run_id):
    result = command("workflow", "status", run_id, "--json")
    if result.returncode:
        return None
    return json.loads(result.stdout)


def incident_terminal_text(record):
    """Read bounded terminal evidence for this run without printing it."""
    incident = record.get("incident_id")
    if not incident:
        return ""
    started = record.get("started_at", record.get("created_at", 0))
    matches = []
    for path in TERMINAL_LOGS.glob("*"):
        if path.suffix not in (".log", ".scrollback"):
            continue
        try:
            stat = path.stat()
            if stat.st_mtime < started - 120:
                continue
            with path.open("rb") as stream:
                head = stream.read(64_000)
                stream.seek(max(0, stat.st_size - 512_000))
                tail = stream.read(512_000)
                sample = (head + tail).decode("utf-8", "replace")
            if incident in sample:
                matches.append(sample)
        except OSError:
            continue
    return "\n".join(matches)


def failure_kind(status, terminal_text=""):
    details = (json.dumps(status, ensure_ascii=True) + terminal_text).lower()
    if any(marker in details for marker in ("rate limit", "usage limit", "five-hour",
                                           "5h limit", "quota exceeded", "resets at")):
        return "quota"
    if any(marker in details for marker in ("connection reset", "disconnected", "websocket",
                                           "transport error", "network error", "timed out")):
        return "connection"
    return None


def start(record):
    incident_id = record["incident_id"]
    packet_path = Path(record["packet_path"])
    packet_validator(incident_id)(packet_path, incident_id, max_age_seconds=900)
    run_id = f"crew-{incident_id}"
    workflow = WORKFLOWS[incident_id.split("-", 1)[0]]
    result = command("workflow", "run", workflow, "--run-id", run_id,
                     "--input", f"incident_id={incident_id}",
                     "--input", f"packet_path={packet_path}", "--detach", "--json")
    if result.returncode and run_status(run_id) is None:
        raise RuntimeError(f"Workflow submission failed: {result.stderr[-500:]}")
    started = int(time.time())
    record.update({"run_id": run_id, "packet_path": str(packet_path),
                   "state": "running", "attempts": 1,
                   "started_at": started,
                   "first_started_at": started, "next_retry_at": 0})


def resume(record):
    if record["attempts"] >= MAX_ATTEMPTS:
        record.update({"state": "needs_review", "reason": "retry_limit"})
        return
    try:
        packet_validator(record["incident_id"])(record["packet_path"], record["incident_id"],
                        max_age_seconds=MAX_RETRY_PACKET_AGE)
    except (OSError, ValueError, KeyError):
        # Never replay a long quota wait against hours-old cluster evidence.
        # A persistent symptom will be observed by the gate as a new incident.
        record.update({"state": "needs_review", "reason": "stale_incident"})
        return
    log_path = QUEUE / f"{record['incident_id']}.resume.log"
    with log_path.open("a", encoding="utf-8") as log:
        subprocess.Popen(("cao", "workflow", "resume", record["run_id"], "--json"),
                         stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                         start_new_session=True)
    record.update({"state": "running", "attempts": record["attempts"] + 1,
                   "started_at": int(time.time()), "next_retry_at": 0})


def cancel_expired(record, current):
    """Cancel the CAO run, retaining ownership if cancellation cannot be confirmed."""
    result = command("workflow", "cancel", record["run_id"], timeout=30)
    if result.returncode:
        latest = run_status(record["run_id"])
        if latest and latest.get("state") == "completed":
            complete(record, current)
        else:
            record["reason"] = "cancel_failed"
    else:
        record.update({"state": "needs_review", "reason": "runtime_limit"})


def complete(record, current):
    if record.get("require_handoff_validation"):
        incident_id = record["incident_id"]
        for stage in ("triage", "rca"):
            try:
                checked_handoff(incident_id, stage)
                if outcome(incident_id, stage).get("status") != "validated":
                    raise HandoffError("validation_record_missing")
            except HandoffError as exc:
                record.update({"state": "needs_review", "reason": f"{stage}:{exc}"})
                return
    record.update({"state": "completed", "completed_at": current})


def reconcile(record):
    current = int(time.time())
    if record["state"] in ("completed", "needs_review"):
        return
    if record["state"] == "queued":
        start(record)
        return
    first_started = record.get("first_started_at", record.get("started_at", current))
    if record["state"] == "waiting" and current - first_started >= RUN_DEADLINE:
        record.update({"state": "needs_review", "reason": "runtime_limit"})
        return
    if record["state"] == "waiting" and current >= record.get("next_retry_at", 0):
        resume(record)
        return
    if record["state"] != "running":
        return
    status = run_status(record["run_id"])
    if status is None:
        if current - first_started >= RUN_DEADLINE:
            cancel_expired(record, current)
        else:
            # Keep ownership; starting another writer while the journal is
            # unavailable could duplicate the investigation.
            record["reason"] = "journal_unavailable"
        return
    state = status.get("state")
    if state == "completed":
        complete(record, current)
    elif state == "cancelled":
        record.update({"state": "needs_review", "reason": "cancelled"})
    elif state == "failed":
        if record.get("require_handoff_validation"):
            for stage in ("triage", "rca"):
                artifact = outcome(record["incident_id"], stage)
                if artifact.get("status") == "failed":
                    record.update({"state": "needs_review", "reason": f"{stage}:{artifact['reason']}"})
                    return
        kind = failure_kind(status, incident_terminal_text(record))
        if current - first_started >= RUN_DEADLINE:
            record.update({"state": "needs_review", "reason": "runtime_limit"})
        elif kind and record["attempts"] < MAX_ATTEMPTS:
            record.update({"state": "waiting", "reason": kind,
                           "next_retry_at": current + (QUOTA_DELAY if kind == "quota" else TRANSIENT_DELAY)})
        else:
            record.update({"state": "needs_review", "reason": kind or state})
    elif current - first_started >= RUN_DEADLINE:
        # CAO also sweeps the in-flight terminal; merely changing queue state
        # would leave the agent running beyond the policy limit.
        cancel_expired(record, current)


def idle(records):
    """No investigation is running or still to run."""
    return not any(record.get("state") in ("queued", "waiting", "running") for record in records)


def main():
    import fcntl  # Linux pod only; helpers remain testable on Windows.
    QUEUE.mkdir(parents=True, exist_ok=True)
    with (QUEUE / ".controller.lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(json.dumps({"execute": False, "output": {}}))
            return
        paths = sorted(path for path in QUEUE.glob("*.json")
                       if INCIDENT_PATTERN.fullmatch(path.stem))
        active = 0
        for path in paths:
            record = json.loads(path.read_text(encoding="utf-8"))
            if record.get("state") == "running":
                reconcile(record)
                save(path, record)
            if record.get("state") == "running":
                active += 1
        for path in paths:
            if active:
                break
            record = json.loads(path.read_text(encoding="utf-8"))
            if record.get("state") not in ("queued", "waiting"):
                continue
            try:
                hold_shared_notes()
            except Exception as exc:
                # Starting now could hand an agent a note nobody approved.
                print(f"unapproved notes not held, starting nothing: {exc}", file=sys.stderr)
                break
            try:
                reconcile(record)
            except Exception as exc:
                record.update({"state": "needs_review", "reason": type(exc).__name__})
                print(f"{path.name}: {exc}", file=sys.stderr)
            save(path, record)
            if record.get("state") == "running":
                active = 1
        try:
            # Runs detached from CAO's flow call, so posting to CAO cannot
            # block the server that is waiting for a gate script.
            flush_pending()
        except Exception as exc:  # Learning is advisory; never block the queue.
            print(f"verification outcome delivery failed: {type(exc).__name__}", file=sys.stderr)
        try:
            if idle(json.loads(path.read_text(encoding="utf-8")) for path in paths):
                maybe_start(command)
        except Exception as exc:  # Learning is advisory; never block the queue.
            print(f"lesson consolidation not started: {type(exc).__name__}: {exc}", file=sys.stderr)
    print(json.dumps({"execute": False, "output": {}}))


def schedule_tick():
    """Return promptly; CAO runs flow scripts in a 30-second server call."""
    QUEUE.mkdir(parents=True, exist_ok=True)
    with (QUEUE / "controller.log").open("a", encoding="utf-8") as log:
        subprocess.Popen((sys.executable, __file__, "--reconcile"),
                         stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                         start_new_session=True, close_fds=True)
    print(json.dumps({"execute": False, "output": {}}))


if __name__ == "__main__":
    try:
        if sys.argv[1:] == ["--reconcile"]:
            main()
        elif not sys.argv[1:]:
            schedule_tick()
        else:
            raise ValueError("Unknown controller option")
    except Exception as exc:
        print(f"crew reconciliation failed: {exc}", file=sys.stderr)
        sys.exit(1)
