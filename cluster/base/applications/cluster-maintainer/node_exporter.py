"""Observe equivalent chart upgrades through named Kubernetes API endpoints."""

import json
import os
import ssl
import time
from pathlib import Path
from urllib.request import Request, urlopen


TOKEN_DIRECTORY = Path("/var/run/secrets/kubernetes.io/serviceaccount")
FLUX = "/apis/kustomize.toolkit.fluxcd.io/v1/namespaces/flux-system/kustomizations"
CHART_TARGETS = {
    "node-exporter": ("monitoring-agents", "daemonsets"),
    "zot": ("zot", "statefulsets"),
}


def chart_resources(profile):
    namespace, kind = CHART_TARGETS[profile]
    return (
        f"/apis/helm.toolkit.fluxcd.io/v2/namespaces/{namespace}/helmreleases/{profile}",
        f"/apis/apps/v1/namespaces/{namespace}/{kind}/{profile}",
    )


def kube_get(path):
    host = os.environ["KUBERNETES_SERVICE_HOST"]
    port = os.environ["KUBERNETES_SERVICE_PORT_HTTPS"]
    context = ssl.create_default_context(cafile=str(TOKEN_DIRECTORY / "ca.crt"))
    request = Request(f"https://{host}:{port}{path}", headers={
        "Authorization": "Bearer " + (TOKEN_DIRECTORY / "token").read_text().strip(),
    })
    with urlopen(request, context=context, timeout=10) as response:
        return json.load(response)


def ready(resource):
    status = resource.get("status", {})
    return status.get("observedGeneration") == resource["metadata"]["generation"] and any(
        condition.get("type") == "Ready" and condition.get("status") == "True"
        for condition in status.get("conditions", [])
    )


def flux_applied(revision):
    for name in ("flux-system", "operators-ready", "config"):
        inventory = kube_get(f"{FLUX}/{name}")
        if not ready(inventory) or inventory["status"].get("lastAppliedRevision") != f"ops/talos_linux@sha1:{revision}":
            return False
    return True


def snapshot(revision, version=None, profile="node-exporter"):
    if not flux_applied(revision):
        return None
    release_path, workload_path = chart_resources(profile)
    release = kube_get(release_path)
    if not ready(release):
        return None
    configured = release["spec"]["chart"]["spec"]["version"]
    latest = next(iter(release["status"].get("history", [])), {})
    if (version and configured != version) or latest.get("chartVersion") != configured or latest.get("status") != "deployed":
        return None
    workload = kube_get(workload_path)
    status = workload.get("status", {})
    if CHART_TARGETS[profile][1] == "daemonsets":
        desired = status.get("desiredNumberScheduled", 0)
        counters = ("updatedNumberScheduled", "numberReady", "numberAvailable")
    else:
        desired = workload["spec"].get("replicas", 0)
        counters = ("replicas", "updatedReplicas", "readyReplicas")
        if not status.get("currentRevision") or status.get("currentRevision") != status.get("updateRevision"):
            return None
    if status.get("observedGeneration") != workload["metadata"]["generation"] or desired < 1:
        return None
    if any(status.get(field) != desired for field in counters):
        return None
    pod = workload["spec"]["template"]["spec"]
    return {container["name"]: container["image"] for container in pod.get("initContainers", []) + pod["containers"]}


def verify_rollout(revision, version, images, timeout=480, profile="node-exporter"):
    deadline = time.monotonic() + timeout
    while True:
        current = snapshot(revision, version, profile)
        if current and (images is None or current == images):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(10)


def upgrade_failed(revision, version, profile):
    if not flux_applied(revision):
        return False
    release_path, _ = chart_resources(profile)
    release = kube_get(release_path)
    status = release.get("status", {})
    return (release["spec"]["chart"]["spec"]["version"] == version
            and status.get("lastAttemptedRevision") == version
            and any(condition.get("type") == "Ready" and condition.get("status") == "False"
                    and condition.get("observedGeneration") == release["metadata"]["generation"]
                    and condition.get("reason") == "UpgradeFailed"
                    for condition in status.get("conditions", [])))
