"""Verify RCA causes against later complete deterministic observations.

This stores only recovery counters and timestamps. CAO owns outcomes and agent
lessons; the evidence for a verified prior cause is read from its original RCA
handoff.

Each confirmed RCA moves through one lifecycle:

    pending   -> symptom absent in two complete observations -> recovered
    recovered -> symptom returns within RECURRENCE_WINDOW    -> recurred
    recovered -> RECURRENCE_WINDOW passes without its return -> durable

Every transition is reported once to CAO's native outcome store under the
original incident session, by the detached crew controller. The RCA outcome records only that an agent claimed
a cause; these later outcomes record whether that claim held up, which is the
signal the retrospector and the operator need to keep or forget a lesson.
"""

import json
import os
import re
import time
from pathlib import Path

from screener_context import redact, validate_handoff, validate_packet

STATE = Path(os.environ.get("CAO_RECOVERY_DIR", "/home/cao/recovery"))
HANDOFFS = Path("/home/cao/handoffs")
INCIDENT = re.compile(r"(screener|infra)-[0-9]{8}T[0-9]{6}Z-[a-f0-9]{8}\Z")
KINDS = ("screener", "infra")
RECURRENCE_WINDOW = 14 * 86400
# Grafana resends a firing infrastructure alert only every six hours, so two
# ten-minute gate ticks without it are weak evidence. Require an hour.
MIN_ABSENT_SECONDS = {"screener": 0, "infra": 3600}
VERIFICATIONS = {
    "recovered": (True, 60, "Symptom absent in later complete observations. "
                            "Recovery alone does not prove the confirmed cause was fixed."),
    "recurred": (False, 0, "Symptom returned within 14 days of recovery. "
                           "The confirmed cause, or the fix for it, did not hold."),
    "durable": (True, 100, "Symptom stayed absent for 14 days after recovery."),
}


def kind_of(incident_id):
    match = INCIDENT.fullmatch(incident_id)
    if not match:
        raise ValueError("Invalid incident ID")
    return match.group(1)


def complete_observation(snapshot):
    """Do not count an absent signal while either application probe is blind."""
    return (snapshot.get("health", {}).get("http_status") == 200
            and snapshot.get("ingestion", {}).get("http_status") == 200)


def infra_signal_key(alert):
    """Identify an infrastructure symptom by alert and target, not by episode."""
    return ":".join(str(alert.get(field, "")) for field in ("alertname", "application", "dataset"))


def signal_keys(packet, kind):
    if kind == "infra":
        alerts = [a["alert"] for a in packet.get("affected_alerts", []) if isinstance(a, dict)
                  and isinstance(a.get("alert"), dict)] or [packet.get("alert", {})]
        return sorted({infra_signal_key(alert) for alert in alerts if alert.get("alertname")})
    key = packet.get("signal", {}).get("key")
    return [key] if isinstance(key, str) and key else []


def record_keys(record):
    keys = record.get("signal_keys") or [record.get("signal_key")]
    return {key for key in keys if isinstance(key, str) and key}


def save(path, document):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def _validator(kind):
    if kind == "infra":
        from infra_context import validate_packet as validate_infra_packet
        return validate_infra_packet
    return validate_packet


def register(packet_path, handoff_path, incident_id):
    """Track only a supported cause; registration is safe on workflow replay."""
    kind = kind_of(incident_id)
    packet = _validator(kind)(packet_path, incident_id)
    handoff = validate_handoff(handoff_path)
    if handoff["incident_id"] != incident_id or handoff["stage"] != "rca":
        raise ValueError("RCA handoff does not match the incident")
    supported = any(isinstance(h, dict) and h.get("cause") and h.get("evidence")
                    for h in handoff["hypotheses"])
    if handoff.get("root_cause_confirmed") is not True or not supported:
        return None
    keys = signal_keys(packet, kind)
    if not keys:
        raise ValueError("Incident has no signal key")
    path = STATE / f"{incident_id}.json"
    if not path.exists():
        save(path, {"incident_id": incident_id, "signal_key": keys[0], "signal_keys": keys,
                    "status": "pending", "healthy_observations": 0, "recovered": False,
                    "unreported": []})
    return path


def status_of(record):
    return record.get("status") or ("recovered" if record.get("recovered") else "pending")


def transition(record, active, kind, now):
    """Advance one record by one complete observation. Returns True if it changed."""
    before = json.dumps(record, sort_keys=True)
    status = status_of(record)
    unreported = record.setdefault("unreported", [])
    if status == "pending":
        if active:
            record.update(healthy_observations=0, absent_since=None)
        else:
            record["absent_since"] = record.get("absent_since") or now
            record["healthy_observations"] = min(2, int(record.get("healthy_observations") or 0) + 1)
            if (record["healthy_observations"] >= 2
                    and now - record["absent_since"] >= MIN_ABSENT_SECONDS[kind]):
                status = "recovered"
                record.update(recovered=True, recovered_at=now)
                unreported.append("recovered")
    elif status == "recovered":
        if "recovered_at" not in record:
            # Records written before this lifecycle existed: start the window now
            # rather than reporting a recovery that happened at an unknown time.
            record["recovered_at"] = now
        elif active and now - record["recovered_at"] <= RECURRENCE_WINDOW:
            status = "recurred"
            record["recurred_at"] = now
            unreported.append("recurred")
        elif now - record["recovered_at"] > RECURRENCE_WINDOW:
            status = "durable"
            record["durable_at"] = now
            unreported.append("durable")
    record["status"] = status
    return json.dumps(record, sort_keys=True) != before


def flush(record, reporter):
    """Report pending transitions in order; keep the rest for the next tick."""
    changed = False
    for result in list(record.get("unreported", [])):
        success, score, note = VERIFICATIONS[result]
        try:
            reporter(record["incident_id"], result, success, score, note)
        except (OSError, ValueError, KeyError):
            # CAO may be restarting. The gate must not fail because learning is down.
            break
        record["unreported"].remove(result)
        changed = True
    return changed


def _default_reporter(*args):
    from native_learning import report_verification
    report_verification(*args)


def observe(active_keys, kind="screener", now=None):
    """Call after a complete gate observation, never after a collection error.

    This only updates local counters. Gates run inside CAO's own flow call, so
    reporting to CAO's API from here could wait on the server running us;
    flush_pending delivers the outcomes from the detached controller instead.
    """
    now = int(time.time() if now is None else now)
    for path in STATE.glob(f"{kind}-*.json"):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if (status_of(record) in ("pending", "recovered")
                and transition(record, bool(record_keys(record) & set(active_keys)), kind, now)):
            save(path, record)


def flush_pending(reporter=None):
    """Deliver unreported verification outcomes for both crews."""
    reporter = reporter or _default_reporter
    for kind in KINDS:
        for path in STATE.glob(f"{kind}-*.json"):
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if record.get("unreported") and flush(record, reporter):
                save(path, record)


def verified_prior_causes(signal_key, kind="screener"):
    """Return up to three causes whose symptom stayed absent twice afterward.

    A cause whose symptom later returned is kept and flagged: the same cause
    may be back, but the earlier fix evidently did not hold.
    """
    causes = []
    for path in STATE.glob(f"{kind}-*.json"):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            incident_id = record.get("incident_id", "")
            if (not record.get("recovered") or signal_key not in record_keys(record)
                    or not INCIDENT.fullmatch(incident_id)):
                continue
            handoff = validate_handoff(HANDOFFS / f"{incident_id}-rca.json")
            if (handoff["incident_id"] != incident_id or handoff["stage"] != "rca"
                    or handoff.get("root_cause_confirmed") is not True):
                continue
            hypothesis = next((h for h in handoff["hypotheses"]
                               if isinstance(h, dict) and h.get("cause") and h.get("evidence")), None)
            if hypothesis:
                causes.append({"incident_id": incident_id,
                               "cause": redact(str(hypothesis["cause"]))[:250],
                               "evidence": redact(str(hypothesis["evidence"]))[:300],
                               "verification": status_of(record)})
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return sorted(causes, key=lambda item: item["incident_id"], reverse=True)[:3]
