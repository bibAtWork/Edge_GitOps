#!/usr/bin/env python3
"""Enqueue one read-only infrastructure investigation per firing episode."""

import hashlib
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from alert_webhook import APP_ALERTS, INFRA, active_alerts, read_state
from crew_controller import QUEUE, enqueue
from gate import decision
from infra_context import collect, write_packet
from recovery_evidence import RULES, alert_age, archive_data, epoch, latest_workflow, match_failure, timeline
from recovery import infra_signal_key, observe, signal_keys, verified_prior_causes

STATE = Path(os.environ.get("CAO_INFRA_GATE_STATE", "/home/cao/infra-gate-state.json"))
STATUS = Path(os.environ.get("CAO_INFRA_GATE_STATUS", "/home/cao/infra-gate-status.json"))


def episode(packet, event_id, started):
    alert = packet.get("alert", {})
    if alert.get("alertname") in APP_ALERTS:
        # One application failing in several ways within an hour is one incident.
        window = int(started) - int(started) % 3600
        return f"app:{alert['application']}:{window}", window
    failure = packet["recovery_failure"]
    if failure:
        at = epoch(failure["at"])
        window = at - at % (15 * 60)
        return "recovery:" + failure["reason"] + f":{window}", window
    return event_id, started


def build_signals(firing, timestamp, bindings=None):
    bindings = bindings if bindings is not None else {}
    alerts = [(key, alert) for key, alert in sorted(firing.items()) if alert["alertname"] in INFRA]
    archive_receipts = []
    archive = archive_data(archive_receipts) if any(a["alertname"] in RULES for _, a in alerts) else {}
    # Alerts of one application share their queries.
    shared = set(RULES) | APP_ALERTS
    scopes = {}
    for key, alert in alerts:
        scope = (alert["alertname"], alert["application"]) if alert["alertname"] in shared else (key,)
        scopes.setdefault(scope, alert)
    with ThreadPoolExecutor(max_workers=8) as pool:
        pending = {scope: pool.submit(collect, alert, archive) for scope, alert in scopes.items()}
        observed = {scope: future.result() for scope, future in pending.items()}
    groups = {}
    for key, alert in alerts:
        scope = (alert["alertname"], alert["application"]) if alert["alertname"] in shared else (key,)
        packet = observed[scope]
        # Match the workflow separately when datasets first fired on different dates.
        started = alert.get("starts_at") or alert.get("first_seen_at") or alert.get("updated_at") or timestamp
        if alert["alertname"] in RULES:
            workflow = latest_workflow(packet["resources"].get("workflows", []), started)
            packet = dict(packet, recovery_workflow=workflow,
                          recovery_failure=match_failure(workflow, started, alert["dataset"]))
        packet = dict(packet, alert=alert)
        event_id = f"{key}:{started}"
        group, anchor = episode(packet, event_id, started)
        entry = groups.setdefault(group, {"key": group, "anchor": anchor,
                                           "confirmed_alert": alert["alertname"], "packets": [],
                                           "archive_receipts": archive_receipts, "events": []})
        entry["packets"].append(packet)
        entry["events"].append(event_id)
    merged = {}
    for entry in groups.values():
        existing = [bindings[event] for event in entry["events"] if event in bindings]
        if existing:
            # Keep the original incident even if the workflow is pruned or
            # a later observation provides a stronger cause than the first.
            known = min(existing, key=lambda binding: (binding["anchor"], binding["key"]))
            entry.update(key=known["key"], anchor=known["anchor"])
            bind(entry, bindings, timestamp)
        prior = merged.get(entry["key"])
        if prior:
            prior["events"].extend(entry["events"])
            prior["packets"].extend(entry["packets"])
        else:
            merged[entry["key"]] = entry
    return list(merged.values())


def bind(signal, bindings, timestamp):
    for event_id in signal["events"]:
        prior = bindings.setdefault(event_id, {"key": signal["key"], "anchor": signal["anchor"]})
        prior["last_seen"] = timestamp


def investigation_packet(signal):
    packets = signal["packets"]
    packet = dict(packets[0])
    receipts = [*signal["archive_receipts"], *(r for p in packets for r in p["tool_receipts"])]
    with ThreadPoolExecutor(max_workers=8) as pool:
        ages = list(pool.map(lambda p: alert_age(p["alert"], receipts)
                             if p["alert"]["alertname"] in RULES else None, packets))
    packet["affected_alerts"] = [
        {"alert": p["alert"], "value": age, "workflow": p["recovery_workflow"],
         "failed_step": p["recovery_failure"]} for p, age in zip(packets, ages)
    ]
    failures = [epoch(p["recovery_failure"]["at"]) for p in packets if p["recovery_failure"]]
    if failures:
        packet["control_plane_timeline"] = timeline(min(failures), receipts)
    packet["tool_receipts"] = receipts
    return packet


def active_signal_keys(firing):
    """Firing infrastructure symptoms, keyed like registered RCA causes."""
    return {infra_signal_key(alert) for alert in firing.values() if alert.get("alertname") in INFRA}


def prior_causes(packet):
    causes = {}
    for key in signal_keys(packet, "infra"):
        for cause in verified_prior_causes(key, kind="infra"):
            causes.setdefault(cause["incident_id"], cause)
    return sorted(causes.values(), key=lambda item: item["incident_id"], reverse=True)[:3]


def incident_for(signal):
    digest = hashlib.sha256(signal["key"].encode()).hexdigest()[:8]
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(signal["anchor"]))
    return f"infra-{stamp}-{digest}"


def main():
    timestamp = int(time.time())
    status = {"last_attempt": timestamp}
    try:
        try:
            alerts, observable = read_state(strict=True), True
        except (OSError, ValueError):
            # A blind gate must not count an alert as absent.
            alerts, observable = {}, False
        firing = active_alerts(alerts, timestamp)
        if observable:
            observe(active_signal_keys(firing), kind="infra", now=timestamp)
        saved = json.loads(STATE.read_text()) if STATE.exists() else {}
        state = saved["decisions"] if saved.get("schema_version") == 2 else saved
        bindings = {event: binding for event, binding in saved.get("bindings", {}).items()
                    if timestamp - binding["last_seen"] < 3 * 86400}
        signals = build_signals(firing, timestamp, bindings)
        selected, state = decision(signals, state, timestamp)
        if selected:
            incident_id = incident_for(selected)
            if not (QUEUE / f"{incident_id}.json").exists():
                packet = investigation_packet(selected)
                packet["verified_prior_causes"] = prior_causes(packet)
                packet = write_packet(packet, incident_id)
                enqueue(incident_id, packet)
            bind(selected, bindings, timestamp)
        STATE.parent.mkdir(parents=True, exist_ok=True)
        temporary = STATE.with_suffix(".tmp")
        temporary.write_text(json.dumps(
            {"schema_version": 2, "decisions": state, "bindings": bindings}), encoding="utf-8")
        os.replace(temporary, STATE)
        status["last_success"] = timestamp
    except Exception as exc:
        print(f"infra gate failed: {type(exc).__name__}: {exc}", file=sys.stderr)
    STATUS.parent.mkdir(parents=True, exist_ok=True)
    try:
        previous = json.loads(STATUS.read_text()) if STATUS.exists() else {}
    except (OSError, ValueError):
        previous = {}
    previous.update(status)
    temporary = STATUS.with_suffix(".tmp")
    temporary.write_text(json.dumps(previous), encoding="utf-8")
    os.replace(temporary, STATUS)
    print(json.dumps({"execute": False, "output": {}}))


if __name__ == "__main__":
    main()
