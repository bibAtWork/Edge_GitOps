"""Verify the workload images and readiness after an approved workload update merges."""

import time
from datetime import datetime, timedelta, timezone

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
    "local-path": (("local-path-storage", "deployments", "local-path-provisioner", ("local-path-provisioner",)),),
}
API = {"jobs": "batch/v1"}

# Running pods say little about a storage provisioner: the failure that cost six days left it
# Running. Its canary CronJob creates, writes and deletes a real volume every five minutes, so
# after the rollout the check waits for one canary that began on the new pod. The values are
# (namespace, Deployment, CronJob).
CANARIES = {"local-path": ("local-path-storage", "local-path-provisioner", "local-path-canary")}
# Flux's apply after the merge, one canary interval, the run, a minute until the Job is deleted,
# and the volume's deletion. The maintainer's own deadline is 13 minutes, and a check that runs
# out of time is read as a regression, so this must stay clear of both (CanaryTimingTest).
TIMEOUTS = {"local-path": 660}
# Two canary intervals: one missed run is tolerated before a merge, two are not.
CANARY_MAX_AGE = timedelta(minutes=10)
GRACE = timedelta(seconds=60)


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


def moment(text):
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def rolled_out_at(deployment):
    """When the Deployment finished rolling out its current template, from its own conditions."""
    for condition in deployment.get("status", {}).get("conditions", []):
        if condition.get("type") == "Progressing" and condition.get("reason") == "NewReplicaSetAvailable":
            return moment(condition["lastUpdateTime"])
    return None


def canary_volume(volume, namespace, name):
    claim = volume.get("spec", {}).get("claimRef", {})
    return claim.get("namespace") == namespace and claim.get("name", "").startswith(name + "-")


def canary_verdict(since, namespace, name, jobs, success, volumes, seen):
    """Decide from one reading whether a canary that began after `since` proved the provisioner.

    Returns (verdict, seen). True: one of its volumes was seen and has since been deleted, and a
    canary succeeded after that volume was created. False: a canary that began after `since` failed.
    None: not proven yet. `seen` maps each such volume to its creation time; it is carried between
    readings because the volume is deleted after the Job that created it.
    """
    fresh = [job for job in jobs if job["metadata"]["name"].startswith(name + "-")
             and moment(job["metadata"]["creationTimestamp"]) > since]
    if any(job.get("status", {}).get("failed") for job in fresh):
        return False, seen
    current = {volume["metadata"]["name"]: moment(volume["metadata"]["creationTimestamp"])
               for volume in volumes if canary_volume(volume, namespace, name)}
    seen = seen | {key: created for key, created in current.items() if created > since}
    return (True if success and any(key not in current and success >= created
                                    for key, created in seen.items()) else None), seen


def canary_healthy(status, now):
    """The latest scheduled canary succeeded recently. Used before a merge, so a break is not blamed on it."""
    success, scheduled = status.get("lastSuccessfulTime"), status.get("lastScheduleTime")
    if not success or not scheduled:
        return False
    success, scheduled = moment(success), moment(scheduled)
    return now - success < CANARY_MAX_AGE and success >= scheduled - GRACE


def canary(update, seen):
    namespace, deployment, cronjob = CANARIES[update.profile]
    since = rolled_out_at(kube_get(f"/apis/apps/v1/namespaces/{namespace}/deployments/{deployment}"))
    if since is None:
        return None, seen
    batch = f"/apis/batch/v1/namespaces/{namespace}"
    jobs = kube_get(f"{batch}/jobs")["items"]
    success = kube_get(f"{batch}/cronjobs/{cronjob}").get("status", {}).get("lastSuccessfulTime")
    volumes = kube_get("/api/v1/persistentvolumes")["items"]
    return canary_verdict(since, namespace, cronjob, jobs, success and moment(success), volumes, seen)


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
    if not all(workload_ready(kube_get(f"/apis/{API.get(kind, 'apps/v1')}/namespaces/{ns}/{kind}/{name}"),
                              kind, containers, image)
               for ns, kind, name, containers in targets):
        return False
    if candidate or update.profile not in CANARIES:
        return True
    # Before the merge the canary must already be passing, or a later failure could not be
    # attributed to the update.
    namespace, _, cronjob = CANARIES[update.profile]
    status = kube_get(f"/apis/batch/v1/namespaces/{namespace}/cronjobs/{cronjob}").get("status", {})
    return canary_healthy(status, datetime.now(timezone.utc))


def verify_rollout(update, revision, timeout=None):
    deadline = time.monotonic() + (timeout or TIMEOUTS.get(update.profile, 480))
    seen = {}
    while True:
        if snapshot(update, revision, candidate=True):
            if update.profile not in CANARIES:
                return True
            verdict, seen = canary(update, seen)
            if verdict is not None:
                return verdict
        if time.monotonic() >= deadline:
            return False
        time.sleep(10)
