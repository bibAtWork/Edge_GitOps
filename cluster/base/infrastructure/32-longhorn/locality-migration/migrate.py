#!/usr/bin/env python3
"""Move the strict-local Longhorn volumes to best-effort, one workload at a time, inside a window.

Why: Longhorn refuses a live engine upgrade for a strict-local volume, so every engine release
leaves those volumes on the old engine until they happen to detach. On a single node with one
replica best-effort places the data exactly where strict-local does and removes the limit.
Longhorn only converts between the two modes while a volume is detached, so each workload is
stopped, converted and started again.

The job runs nightly at 02:00 UTC, after the 01:00 recovery points and before the 03:00 promotion,
does nothing once every volume is converted, and can be deleted then. It is built to fail closed:

  * it stops a workload only inside the window and only when a validated recovery point is fresh
    and a copy of one is verified in AWS (the proof the weekly upgrade gate demands);
  * it handles one workload at a time and stops at the first failure;
  * whatever happens after a workload was stopped, it is started again (also on SIGTERM), and a
    run that was killed hard is repaired by the next run before it does anything else.

`--dry-run` evaluates every guard and prints the plan without changing anything.
"""
import json
import os
import signal
import ssl
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

LONGHORN_NAMESPACE = "longhorn-system"
BACKUP_NAMESPACE = "backup-system"
TARGET_LOCALITY = "best-effort"
MARK = "homelab.local/locality-migration"
HIBERNATION = "cnpg.io/hibernation"

# Minutes after 00:00 UTC. The window the maintenance may use, and how long a workload needs at
# most (stop, convert, upgrade the engine, start, recover); a workload is not begun after that.
WINDOW = (60, 180)
UNIT_BUDGET_MINUTES = 25
LOCAL_POINT_MAX_AGE = timedelta(hours=4)
AWS_POINT_MAX_AGE = timedelta(hours=26)

STOP_TIMEOUT = 600
UPGRADE_TIMEOUT = 420
START_TIMEOUT = 900
POLL_SECONDS = 5


class Refused(Exception):
    """A guard did not hold. Nothing was changed, or what was changed has been undone."""


class Unit:
    """One workload and the volumes it holds. `application` is the recovery system's name for it."""

    def __init__(self, namespace, kind, name, claims):
        self.namespace, self.kind, self.name, self.claims = namespace, kind, name, tuple(claims)
        self.application = namespace

    def __repr__(self):
        return f"{self.namespace}/{self.name}"


# Least critical first, so that a mistake shows where it costs the least.
UNITS = (
    Unit("real-estate-screener", "cnpg", "screener-pg", ["screener-pg-1"]),
    Unit("lakehouse", "cnpg", "lakehouse-pg", ["lakehouse-pg-1"]),
    Unit("paperless", "deployment", "paperless-ngx", ["paperless-data-lh"]),
    Unit("immich", "cnpg", "immich-pg", ["immich-pg-1", "immich-pg-1-wal"]),
    Unit("keycloak", "cnpg", "keycloak-pg", ["keycloak-pg-1", "keycloak-pg-1-wal"]),
)


# --- decisions, as pure functions -----------------------------------------------------------

def minutes_utc(now):
    now = now.astimezone(timezone.utc)
    return now.hour * 60 + now.minute


def in_window(now):
    return WINDOW[0] <= minutes_utc(now) < WINDOW[1]


def may_start(now):
    return WINDOW[0] <= minutes_utc(now) <= WINDOW[1] - UNIT_BUDGET_MINUTES


def image_name(image):
    return (image or "").removeprefix("docker.io/")


def volumes_of(unit, volumes):
    """The unit's volumes by claim, and the claims no volume was found for."""
    found, claims = [], set()
    for volume in volumes:
        status = volume.get("status", {}).get("kubernetesStatus", {})
        if status.get("namespace") == unit.namespace and status.get("pvcName") in unit.claims:
            found.append(volume)
            claims.add(status["pvcName"])
    return found, [c for c in unit.claims if c not in claims]


def pending(unit, volumes):
    return [v for v in volumes_of(unit, volumes)[0]
            if v.get("spec", {}).get("dataLocality") == "strict-local"]


def parse_time(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _argument(workflow, name):
    for parameter in workflow.get("spec", {}).get("arguments", {}).get("parameters", []):
        if parameter.get("name") == name:
            return parameter.get("value")
    return None


def recovery_proof(application, workflows, now):
    """(True, why) when the application has a fresh validated point and a verified AWS copy.

    The same proof as the weekly upgrade gate, with one more condition: the newest validated point
    must be recent, because this run stops the database and the point is what would be restored.
    A recovery-point Workflow succeeds only when its restore test passed; a promote Workflow only
    when every point it copied was verified in AWS.
    """
    points, promotions = [], []
    for workflow in workflows:
        template = workflow.get("spec", {}).get("workflowTemplateRef", {}).get("name")
        status = workflow.get("status", {})
        if _argument(workflow, "application") != application or status.get("phase") != "Succeeded":
            continue
        if template == "recovery-point" and status.get("finishedAt"):
            points.append(parse_time(status["finishedAt"]))
        elif template == "promote" and status.get("startedAt"):
            promotions.append(parse_time(status["startedAt"]))
    if not points:
        return False, f"{application} has no validated recovery point"
    newest = max(points)
    if now - newest > LOCAL_POINT_MAX_AGE:
        return False, f"{application}: newest validated recovery point finished {newest:%Y-%m-%dT%H:%M:%SZ}, older than 4h"
    for point in sorted(points, reverse=True):
        if now - point > AWS_POINT_MAX_AGE:
            break
        if any(promoted >= point for promoted in promotions):
            return True, f"{application}: validated point {newest:%H:%M}Z, copy in AWS verified for {point:%Y-%m-%d %H:%M}Z"
    return False, f"{application}: no validated recovery point under 26h old has a verified copy in AWS"


def cluster_healthy(cluster):
    return (cluster.get("status", {}).get("phase") == "Cluster in healthy state"
            and cluster.get("status", {}).get("readyInstances") == cluster.get("spec", {}).get("instances"))


def volume_ready(volume):
    spec, status = volume.get("spec", {}), volume.get("status", {})
    return (status.get("state") == "attached" and status.get("robustness") == "healthy"
            and spec.get("dataLocality") == TARGET_LOCALITY)


def engine_current(volume, default_image):
    spec, status = volume.get("spec", {}), volume.get("status", {})
    return (image_name(spec.get("image")) == image_name(default_image)
            and image_name(status.get("currentImage")) == image_name(default_image))


# --- Kubernetes ------------------------------------------------------------------------------

class Kube:
    def __init__(self):
        directory = Path("/var/run/secrets/kubernetes.io/serviceaccount")
        self.base = f"https://{os.environ['KUBERNETES_SERVICE_HOST']}:{os.environ['KUBERNETES_SERVICE_PORT_HTTPS']}"
        self.context = ssl.create_default_context(cafile=str(directory / "ca.crt"))
        self.token_file = directory / "token"

    def request(self, method, path, body=None, content_type="application/json"):
        headers = {"Authorization": "Bearer " + self.token_file.read_text().strip(), "Accept": "application/json"}
        data = None
        if body is not None:
            data, headers["Content-Type"] = json.dumps(body).encode(), content_type
        try:
            with urlopen(Request(self.base + path, data=data, method=method, headers=headers),
                         context=self.context, timeout=30) as response:
                return json.loads(response.read() or b"{}")
        except HTTPError as error:
            raise Refused(f"{method} {path}: {error.code} {error.read().decode()[:300]}") from None

    def get(self, path):
        return self.request("GET", path)

    def patch(self, path, body):
        return self.request("PATCH", path, body, "application/merge-patch+json")


def longhorn(path):
    return f"/apis/longhorn.io/v1beta2/namespaces/{LONGHORN_NAMESPACE}/{path}"


def workload_path(unit):
    if unit.kind == "cnpg":
        return f"/apis/postgresql.cnpg.io/v1/namespaces/{unit.namespace}/clusters/{unit.name}"
    return f"/apis/apps/v1/namespaces/{unit.namespace}/deployments/{unit.name}"


class Run:
    def __init__(self, kube, clock=None, sleep=time.sleep, out=print):
        self.kube, self.sleep, self.out = kube, sleep, out
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def log(self, message):
        self.out(f"[{self.clock():%H:%M:%S}] {message}")

    def wait(self, what, predicate, timeout):
        deadline = self.clock() + timedelta(seconds=timeout)
        while True:
            value = predicate()
            if value:
                return value
            if self.clock() >= deadline:
                raise Refused(f"timed out after {timeout}s waiting for {what}")
            self.sleep(POLL_SECONDS)

    def volumes(self):
        return self.kube.get(longhorn("volumes")).get("items", [])

    def default_image(self):
        return self.kube.get(longhorn("settings/default-engine-image")).get("value", "")

    def unit_volumes(self, unit):
        return volumes_of(unit, self.volumes())[0]

    # -- stopping and starting the workload ---------------------------------------------------

    def stop(self, unit):
        path = workload_path(unit)
        resource = self.kube.get(path)
        annotations = resource.get("metadata", {}).get("annotations") or {}
        if MARK in annotations:
            raise Refused(f"{unit} is already marked by an earlier run")
        stamp = f"{self.clock():%Y-%m-%dT%H:%M:%SZ}"
        if unit.kind == "cnpg":
            if annotations.get(HIBERNATION) == "on":
                raise Refused(f"{unit} is hibernated by someone else")
            self.kube.patch(path, {"metadata": {"annotations": {MARK: stamp, HIBERNATION: "on"}}})
        else:
            replicas = resource.get("spec", {}).get("replicas", 1)
            if not replicas:
                raise Refused(f"{unit} is already scaled to zero")
            self.kube.patch(path, {"metadata": {"annotations": {MARK: f"replicas={replicas}"}}})
            self.kube.patch(path + "/scale", {"spec": {"replicas": 0}})
        self.log(f"{unit}: stopped")

    def resume(self, unit):
        path = workload_path(unit)
        resource = self.kube.get(path)
        annotations = resource.get("metadata", {}).get("annotations") or {}
        if MARK not in annotations:
            return False
        if unit.kind == "cnpg":
            self.kube.patch(path, {"metadata": {"annotations": {MARK: None, HIBERNATION: None}}})
        else:
            replicas = int(annotations[MARK].partition("=")[2] or 1)
            self.kube.patch(path + "/scale", {"spec": {"replicas": replicas}})
            self.kube.patch(path, {"metadata": {"annotations": {MARK: None}}})
        self.log(f"{unit}: started again")
        return True

    def healthy(self, unit):
        resource = self.kube.get(workload_path(unit))
        if unit.kind == "cnpg":
            return cluster_healthy(resource)
        status, spec = resource.get("status", {}), resource.get("spec", {})
        return bool(spec.get("replicas")) and status.get("availableReplicas") == spec.get("replicas")

    # -- one workload -------------------------------------------------------------------------

    def migrate(self, unit):
        default = self.default_image()
        targets = pending(unit, self.volumes())
        names = [v["metadata"]["name"] for v in targets]
        try:
            self.stop(unit)
            self.wait(f"{unit} volumes to detach",
                      lambda: all(v.get("status", {}).get("state") == "detached"
                                  for v in self.unit_volumes(unit)), STOP_TIMEOUT)
            for name in names:
                self.kube.patch(longhorn(f"volumes/{name}"), {"spec": {"dataLocality": TARGET_LOCALITY}})
                self.log(f"{unit}: {name} is now {TARGET_LOCALITY}")
            try:
                self.wait(f"{unit} engines to upgrade",
                          lambda: all(engine_current(v, default) for v in self.unit_volumes(unit)),
                          UPGRADE_TIMEOUT)
                self.log(f"{unit}: engines on {image_name(default)}")
            except Refused as error:
                # Not fatal: the volumes are best-effort now, so Longhorn upgrades them live once attached.
                self.log(f"{unit}: WARN {error}; the engine upgrade follows once the volume is attached")
        finally:
            # Always, whatever went wrong above: a workload that was stopped here must not stay
            # stopped. resume() does nothing for a workload this run never marked.
            try:
                self.resume(unit)
            except Refused as error:
                self.log(f"{unit}: COULD NOT START AGAIN, needs manual action: {error}")
                raise
        self.wait(f"{unit} to be healthy", lambda: self.healthy(unit), START_TIMEOUT)
        self.wait(f"{unit} volumes to be attached and healthy",
                  lambda: all(volume_ready(v) for v in self.unit_volumes(unit)), START_TIMEOUT)
        self.log(f"{unit}: DONE")

    # -- the run --------------------------------------------------------------------------------

    def repair(self):
        """Start again anything an interrupted run left stopped."""
        for unit in UNITS:
            if self.resume(unit):
                self.log(f"{unit}: was left stopped by an interrupted run; started again")

    def preconditions(self):
        for unit in UNITS:
            if unit.kind == "cnpg" and not cluster_healthy(self.kube.get(workload_path(unit))):
                raise Refused(f"{unit} is not healthy; nothing is stopped while a database is degraded")
        nodes = self.kube.get(longhorn("nodes")).get("items", [])
        for node in nodes:
            conditions = {c["type"]: c["status"] for c in node.get("status", {}).get("conditions", [])}
            if conditions.get("Ready") != "True" or conditions.get("Schedulable") != "True":
                raise Refused(f"Longhorn node {node['metadata']['name']} is not ready and schedulable")
        if not nodes:
            raise Refused("no Longhorn node found")

    def run(self, dry_run=False):
        if not dry_run:
            self.repair()
        volumes = self.volumes()
        todo = []
        for unit in UNITS:
            found, missing = volumes_of(unit, volumes)
            if missing:
                raise Refused(f"{unit}: no Longhorn volume for claim(s) {', '.join(missing)}")
            if pending(unit, volumes):
                todo.append(unit)
        if not todo:
            self.log("nothing to migrate: no strict-local volume left")
            return 0
        self.log("to migrate: " + ", ".join(str(u) for u in todo))
        if not dry_run and not in_window(self.clock()):
            self.log(f"outside the {WINDOW[0] // 60:02d}:00-{WINDOW[1] // 60:02d}:00 UTC window; nothing is stopped")
            return 0
        self.preconditions()
        workflows = self.kube.get(f"/apis/argoproj.io/v1alpha1/namespaces/{BACKUP_NAMESPACE}/workflows").get("items", [])
        for unit in todo:
            if not dry_run and not may_start(self.clock()):
                self.log(f"too late in the window to begin {unit}; the rest waits for the next night")
                return 0
            proven, why = recovery_proof(unit.application, workflows, self.clock())
            if not proven:
                raise Refused(why)
            self.log(f"{unit}: {why}")
            if dry_run:
                self.log(f"{unit}: would stop, convert {len(pending(unit, volumes))} volume(s), start and verify")
                continue
            self.migrate(unit)
        return 0


def main(argv=None, kube=None):
    argv = sys.argv[1:] if argv is None else argv

    def terminated(signum, frame):
        raise SystemExit(f"terminated by signal {signum}")

    signal.signal(signal.SIGTERM, terminated)
    run = Run(kube or Kube())
    try:
        return run.run(dry_run="--dry-run" in argv)
    except Refused as error:
        run.log(f"REFUSED: {error}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
