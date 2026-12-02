"""Project recovery failures and collect bounded, historical metric evidence."""

import json
import math
import re
import urllib.error
import urllib.parse
import urllib.request

from screener_context import kube_get, parse_time

ARCHIVE = "/api/v1/namespaces/backup-system/configmaps/cao-recovery-evidence"
VM = "http://vmsingle-vmstack-victoria-metrics-k8s-stack.monitoring.svc:8428/api/v1/query"
RULES = {
    "RecoveryPointStale": (26, "recovery_dataset_validated_timestamp", "3d"),
    "RecoveryOffsiteStale": (48, "recovery_dataset_remote_verified_timestamp", "5d"),
}
REASONS = {
    "kyverno_admission_unreachable": "Kyverno admission webhook was unreachable",
    "cnpg_admission_unreachable": "CloudNativePG admission webhook was unreachable",
    "etcd_request_timeout": "An API request timed out in etcd",
}
WEBHOOK = re.compile(r"failed calling webhook.*?(kyverno|\.cnpg\.io).*?"
                     r"(?:no route to host|connection refused)", re.I | re.S)


def reason_for_message(message):
    match = WEBHOOK.search(message)
    if match:
        return ("kyverno_admission_unreachable" if match[1].lower() == "kyverno"
                else "cnpg_admission_unreachable")
    if "etcdserver: request timed out" in message.lower():
        return "etcd_request_timeout"
    return None


def epoch(value):
    parsed = parse_time(value) if isinstance(value, str) else None
    return int(parsed.timestamp()) if parsed and parsed.tzinfo else None


def archive_data(receipts):
    try:
        return kube_get(ARCHIVE, receipts=receipts).get("data") or {}
    except (OSError, ValueError):
        return {}


def workflow_status(item, archive):
    source = item.get("status", {})
    name = item.get("metadata", {}).get("name", "")
    evidence = {}
    if re.fullmatch(r"recovery-point-[a-z0-9-]+-[0-9]{10}", name):
        application, scheduled = name.removeprefix("recovery-point-").rsplit("-", 1)
        parts = archive.get(f"{application}-{int(scheduled) // 86400 % 8}", "").split()
        if parts and parts[0] == name:
            for entry in parts[1:]:
                pod, _, code = entry.partition("=")
                if code in REASONS:
                    evidence[pod] = code
    failures = []
    for node in (source.get("nodes") or {}).values():
        if node.get("type") != "Pod" or node.get("phase") not in ("Error", "Failed"):
            continue
        step = node.get("displayName") or node.get("templateName")
        if not isinstance(step, str) or not re.fullmatch(r"[a-zA-Z0-9_().-]{1,100}", step):
            continue
        # Argo uses either the node ID or <workflow>-<template>-<node hash>
        # as the Pod name, depending on the pod-name version.
        node_id = node.get("id") or ""
        archived = next((code for pod, code in evidence.items()
                         if node_id and (pod == node_id or
                         pod.endswith("-" + node_id.removeprefix(name + "-")))), None)
        code = reason_for_message(node.get("message") or "") or archived
        dataset = re.search(r"(?:^|,)dataset:([a-z0-9._-]{1,80})(?:,|\))",
                            node.get("name") or "")
        failures.append({"step": step, "phase": node["phase"],
                         "dataset": dataset[1] if dataset else None,
                         "at": node.get("finishedAt") or node.get("startedAt"),
                         "reason": code, "error": REASONS.get(code),
                         "source": "archived_pod_log" if archived and archived == code
                                   else "workflow_node_status"})
    return sorted(failures, key=lambda failure: (
        not bool(failure["reason"]), failure["at"] or "", failure["step"]))[:12]


def latest_workflow(workflows, timestamp):
    candidates = []
    for workflow in workflows:
        status = workflow["status"]
        started = epoch(status.get("startedAt") or workflow["created"])
        if started and 0 <= timestamp - started <= 3 * 86400:
            candidates.append((started, workflow))
    return max(candidates, key=lambda candidate: candidate[0])[1] if candidates else None


def match_failure(workflow, timestamp, dataset):
    if workflow:
        shared = None
        for failure in workflow["status"].get("failed_steps", []):
            at = epoch(failure["at"])
            if failure["reason"] and at and at <= timestamp:
                if failure["dataset"] == dataset:
                    return failure
                # The record step publishes the state for all datasets. A
                # cleanup failure does not establish a stale recovery point.
                if not failure["dataset"] and re.fullmatch(r"record(?:\([0-9]+\))?", failure["step"]):
                    shared = shared or failure
        return shared
    return None


def metric_query(expr, at, receipts, observation):
    url = VM + "?" + urllib.parse.urlencode({"query": expr, "time": at})
    try:
        with urllib.request.urlopen(url, timeout=4) as response:
            result = json.loads(response.read(64_000))
        if result.get("status") != "success":
            raise ValueError("VictoriaMetrics query failed")
        receipts.append({"method": "GET", "target": "victoriametrics:" + observation,
                         "status": 200, "evaluated_at": at})
        samples = {}
        for series in result["data"]["result"]:
            number = float(series["value"][1])
            if math.isfinite(number):
                samples[series["metric"].get("evidence", observation)] = number
        return samples
    except (OSError, ValueError, TypeError, KeyError, IndexError):
        receipts.append({"method": "GET", "target": "victoriametrics:" + observation,
                         "status": None, "evaluated_at": at})
        return {}


def alert_age(alert, receipts):
    threshold, metric, lookback = RULES[alert["alertname"]]
    timestamp = alert.get("starts_at") or alert.get("first_seen_at") or alert.get("updated_at")
    value = alert.get("first_value")
    if timestamp is not None:
        selector = "{" + ",".join(f"{key}={json.dumps(alert[key])}"
                                  for key in ("application", "dataset")) + "}"
        series = f"max(last_over_time({metric}{selector}[{lookback}]))"
        # Match the Grafana rule. A 999 sentinel represents no successful
        # recovery point for a policy dataset, never a measured age.
        query = (f"(time() - {series}) / 3600 or "
                 f"(max(last_over_time(recovery_policy_dataset{selector}[2h])) * 0 + 999)")
        historic = metric_query(query, timestamp, receipts, "age_hours").get("age_hours")
    else:
        historic = None
    return {"threshold_hours": threshold, "evaluated_at": timestamp,
            "first_webhook_age_hours": value, "reconstructed_age_hours": historic,
            "never_validated_sentinel": historic == 999 or value == 999}


def timeline(at, receipts):
    observations = {
        "etcd_wal_fsync_p99_seconds": "etcd_disk_wal_fsync_duration_seconds_bucket",
        "etcd_backend_commit_p99_seconds": "etcd_disk_backend_commit_duration_seconds_bucket",
    }
    queries = {label: f"max_over_time(histogram_quantile(0.99, sum by (le) "
               f"(rate({metric}[5m])))[20m:1m])" for label, metric in observations.items()}
    for label, namespace, pod in (
        ("kyverno_admission_restarts", "kyverno", "kyverno-admission-controller-.*"),
        ("cilium_operator_restarts", "kube-system", "cilium-operator-.*"),
    ):
        selector = f'namespace="{namespace}",pod=~"{pod}"'
        queries[label] = f"sum(increase(kube_pod_container_status_restarts_total{{{selector}}}[20m]))"
    expression = " or ".join(f'label_replace({query}, "evidence", "{label}", "", "")'
                             for label, query in queries.items())
    return {"failure_at": at, "window_end": at + 600, "window_minutes": 20,
            "samples": metric_query(expression, at + 600, receipts, "control_plane")}
