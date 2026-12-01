"""Observe node-exporter through named, read-only Kubernetes API endpoints."""

import json
import os
import ssl
import time
from pathlib import Path
from urllib.request import Request, urlopen


TOKEN_DIRECTORY = Path("/var/run/secrets/kubernetes.io/serviceaccount")
FLUX = "/apis/kustomize.toolkit.fluxcd.io/v1/namespaces/flux-system/kustomizations"
RELEASE = "/apis/helm.toolkit.fluxcd.io/v2/namespaces/monitoring-agents/helmreleases/node-exporter"
DAEMONSET = "/apis/apps/v1/namespaces/monitoring-agents/daemonsets/node-exporter"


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


def snapshot(revision, version=None):
    for name in ("flux-system", "operators-ready", "config"):
        inventory = kube_get(f"{FLUX}/{name}")
        if not ready(inventory) or inventory["status"].get("lastAppliedRevision") != f"ops/talos_linux@sha1:{revision}":
            return None
    release = kube_get(RELEASE)
    if not ready(release):
        return None
    configured = release["spec"]["chart"]["spec"]["version"]
    latest = next(iter(release["status"].get("history", [])), {})
    if (version and configured != version) or latest.get("chartVersion") != configured or latest.get("status") != "deployed":
        return None
    ds = kube_get(DAEMONSET)
    status = ds["status"]
    desired = status.get("desiredNumberScheduled", 0)
    if status.get("observedGeneration") != ds["metadata"]["generation"] or desired < 1:
        return None
    if any(status.get(field) != desired for field in ("updatedNumberScheduled", "numberReady", "numberAvailable")):
        return None
    return {container["name"]: container["image"] for container in ds["spec"]["template"]["spec"]["containers"]}


def verify_rollout(revision, version, images, timeout=480):
    deadline = time.monotonic() + timeout
    while True:
        if snapshot(revision, version) == images:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(10)
