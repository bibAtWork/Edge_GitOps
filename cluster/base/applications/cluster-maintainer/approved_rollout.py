"""Verify the workload images and readiness after an approved workload update merges."""

import time

from node_exporter import FLUX, kube_get, ready


# Where each profile's workloads run. Which diffs qualify is decided by
# renovate_workload_policy; the images to expect come from that decision.
TARGETS = {
    "dagster": (("lakehouse", "deployments", "lakehouse-dagster", ("prepare-home", "web", "daemon")),),
    "otel": (
        ("monitoring-agents", "daemonsets", "otel-agent", ("otel-agent",)),
        ("monitoring", "deployments", "otel-collector-gateway", ("otel-gateway",)),
    ),
}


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


def snapshot(update, revision, candidate=False):
    """True when Flux applied the revision and every target runs the old (or, for a candidate, new) image."""
    for name in ("flux-system", "operators-ready", "config"):
        inventory = kube_get(f"{FLUX}/{name}")
        if not ready(inventory) or inventory["status"].get("lastAppliedRevision") != f"ops/talos_linux@sha1:{revision}":
            return False
    image = update.new if candidate else update.old
    return all(workload_ready(kube_get(f"/apis/apps/v1/namespaces/{ns}/{kind}/{name}"), kind, containers, image)
               for ns, kind, name, containers in TARGETS[update.profile])


def verify_rollout(update, revision, timeout=480):
    deadline = time.monotonic() + timeout
    while True:
        if snapshot(update, revision, candidate=True):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(10)
