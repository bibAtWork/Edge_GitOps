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
    # Flux re-creates this Job when its image changes. Completing with the new image
    # means the real bucket bootstrap ran against the live S3 endpoint.
    "aws-cli": (("seaweedfs", "jobs", "seaweedfs-bucket-init", ("create-buckets",)),),
}
API = {"jobs": "batch/v1"}


def workload_ready(item, kind, containers, image):
    status = item.get("status", {})
    spec = item["spec"]
    if kind == "jobs":
        # A Job has no observedGeneration: it is complete once, and any failed pod is a failure.
        if status.get("succeeded") != 1 or status.get("failed") or status.get("active"):
            return False
        images = {c["name"]: c["image"] for c in spec["template"]["spec"]["containers"]}
        return all(images.get(container) == image for container in containers)
    if status.get("observedGeneration") != item["metadata"]["generation"]:
        return False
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
    # A finished Job is deleted a few minutes after it completes, so it cannot serve as a
    # baseline. Only the candidate check, which runs right after Flux re-creates it, needs it.
    targets = [target for target in TARGETS[update.profile] if candidate or target[1] != "jobs"]
    return all(workload_ready(kube_get(f"/apis/{API.get(kind, 'apps/v1')}/namespaces/{ns}/{kind}/{name}"),
                              kind, containers, image)
               for ns, kind, name, containers in targets)


def verify_rollout(update, revision, timeout=480):
    deadline = time.monotonic() + timeout
    while True:
        if snapshot(update, revision, candidate=True):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(10)
