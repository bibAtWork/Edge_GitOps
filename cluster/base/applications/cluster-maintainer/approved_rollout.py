"""Verify the workload images and readiness for two explicitly approved PRs."""

import hashlib
import json
import time

from node_exporter import FLUX, kube_get, ready


APPROVALS = {
    1365: ("dagster", "11728b40ce001fc18457cd3bf66a81a137eb80eea4a106af6febe4e1d6989e1e"),
    1401: ("otel", "153330ee9eaadb2bf4e9d7131b8cf1b496a0e6b916018a024f648aa0c5f2a6f8"),
}
TARGETS = {
    "dagster": (("lakehouse", "deployments", "lakehouse-dagster", ("prepare-home", "web", "daemon")),),
    "otel": (
        ("monitoring-agents", "daemonsets", "otel-agent", ("otel-agent",)),
        ("monitoring", "deployments", "otel-collector-gateway", ("otel-gateway",)),
    ),
}
DAGSTER_OLD = ("docker.io/dagster/dagster-k8s:1.13.30@sha256:"
               "97501f446455fb486cb3009ee83406cc98fd2ed4873bfeb2705b5bab1f731a8b")
DAGSTER_NEW = ("docker.io/dagster/dagster-k8s:1.13.31@sha256:"
               "b6c159eaca626f9a291effaa0e1f7ea9c8986bd8c9099124488367e099da1653")
IMAGES = {
    "dagster": (DAGSTER_OLD, DAGSTER_NEW),
    "otel": ("otel/opentelemetry-collector-contrib:0.165.0",
             "otel/opentelemetry-collector-contrib:0.166.0"),
}


def approved_patch(number, files):
    profile, expected = APPROVALS[number]
    if not files or any(item["status"] != "modified" or not item.get("patch") for item in files):
        return None
    edits = sorted((item["filename"], [line for line in item["patch"].splitlines() if line.startswith(("+", "-"))])
                   for item in files)
    digest = hashlib.sha256(json.dumps(edits, separators=(",", ":"), ensure_ascii=True).encode()).hexdigest()
    return profile if digest == expected else None


def workload_ready(item, kind, containers, image):
    status = item.get("status", {})
    if status.get("observedGeneration") != item["metadata"]["generation"]:
        return False
    spec = item["spec"]
    if kind == "daemonsets":
        desired = status.get("desiredNumberScheduled", 0)
        counters = ("updatedNumberScheduled", "numberReady", "numberAvailable")
    else:
        desired = spec.get("replicas", 0)
        counters = ("replicas", "updatedReplicas", "readyReplicas", "availableReplicas")
    if desired < 1 or any(status.get(key) != desired for key in counters):
        return False
    pod = spec["template"]["spec"]
    images = {c["name"]: c["image"] for c in pod.get("initContainers", []) + pod["containers"]}
    return all(images.get(container) == image for container in containers)


def snapshot(profile, revision, candidate=False):
    for name in ("flux-system", "operators-ready", "config"):
        inventory = kube_get(f"{FLUX}/{name}")
        if not ready(inventory) or inventory["status"].get("lastAppliedRevision") != f"ops/talos_linux@sha1:{revision}":
            return False
    image = IMAGES[profile][int(candidate)]
    return all(workload_ready(kube_get(f"/apis/apps/v1/namespaces/{ns}/{kind}/{name}"), kind, containers, image)
               for ns, kind, name, containers in TARGETS[profile])


def verify_rollout(profile, revision, timeout=480):
    deadline = time.monotonic() + timeout
    while True:
        if snapshot(profile, revision, candidate=True):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(10)
