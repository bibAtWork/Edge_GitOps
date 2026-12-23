"""When a Renovate update may merge, and whether the cluster survived it.

The maintainer merges every update that is not a major version. Updates without a
check of their own are judged by the cluster as a whole: it has to be healthy before
the merge and healthy again after Flux applied it. Components that hold data or carry
all traffic merge only in the night window, after that night's recovery points.

The rules here are pure functions over API responses; `get` is the only way in.
"""

import json
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import NamedTuple
from urllib.parse import quote
from urllib.request import urlopen

from node_exporter import FLUX


# Minutes after midnight UTC. Recovery points start at 01:00; the last merge of a night
# leaves room for its verification before promotion at 03:00.
WINDOW = (60, 160)
# A window-bound update is rebased only while it can still merge: a rebase before the window
# goes stale, because every other merge moves the branch. The last one leaves this long for a
# check that failed on a download to be run again and still merge.
CHECKS_WITH_RETRIES = 60
REBASE_WINDOW = (WINDOW[0], WINDOW[1] - CHECKS_WITH_RETRIES)
POINT_MAX_AGE = timedelta(hours=4)

# What each component needs is declared in apps.json, not here: whether it merges only in the
# window, and whether a revert can take it back. A new component is one line there.
CATALOG = json.loads(Path(__file__).with_name("apps.json").read_text(encoding="utf-8"))
# A database image is written in places the catalog cannot name by path (restore drills).
WINDOW_LINES = re.compile(r"cloudnative-pg/postgresql|cloudnative-vectorchord|plugin-barman-cloud")

# The one definition of a broken workload (the homelab-broken VMRule). The trailing dot keeps the
# resolver from trying search domains, which the DNS policy refuses.
METRICS = "http://vmsingle-vmstack-victoria-metrics-k8s-stack.monitoring.svc.cluster.local.:8428"

# Files that never reach the cluster: CI, documentation and the operator's workstation.
OUTSIDE_CLUSTER = (".github/", "bootstrap/", "docs/")

MIGRATION_MARK = "homelab.local/locality-migration"
VOLUMES = "/apis/longhorn.io/v1beta2/namespaces/longhorn-system/volumes"
HIBERNATION = "cnpg.io/hibernation"


class ClusterUpdate(NamedTuple):
    window: bool
    revertible: bool


def settings(path):
    """The catalog's rules for one file; the stricter value wins where several entries match."""
    matched = [CATALOG["components"][part] for part in path.split("/")[:-1] if part in CATALOG["components"]]
    matched += [rule for rule in CATALOG["files"] if rule["contains"] in path]
    night = any(rule.get("window") == "night" for rule in matched)
    hold = any(rule.get("revert") == "hold" for rule in matched)
    return {"window": night, "hold": hold}


def describe(files):
    """What kind of update a PR's changed files are, or None when nothing reaches the cluster."""
    paths = [entry["filename"] for entry in files]
    if all(path.startswith(OUTSIDE_CLUSTER) for path in paths):
        return None
    changed = [line for entry in files for line in (entry.get("patch") or "").splitlines()
               if line.startswith(("+", "-"))]
    data_image = any(WINDOW_LINES.search(line) for line in changed)
    # A diff GitHub omits for size cannot be classified, so it gets the careful treatment.
    unreadable = any(not entry.get("patch") for entry in files)
    rules = [settings(path) for path in paths if path.startswith("cluster/")]
    window = data_image or unreadable or any(rule["window"] for rule in rules)
    revertible = not (data_image or unreadable or any(rule["hold"] for rule in rules))
    return ClusterUpdate(window, revertible)


def minute_of_day(now):
    now = now.astimezone(timezone.utc)
    return now.hour * 60 + now.minute


def in_window(now):
    return WINDOW[0] <= minute_of_day(now) < WINDOW[1]


def may_rebase(now):
    return REBASE_WINDOW[0] <= minute_of_day(now) < REBASE_WINDOW[1]


def condition_true(resource, kind="Ready"):
    return any(c.get("type") == kind and c.get("status") == "True"
               for c in resource.get("status", {}).get("conditions", []))


def reconciled(resource):
    if resource.get("spec", {}).get("suspend"):
        return True
    return (resource.get("status", {}).get("observedGeneration") == resource["metadata"]["generation"]
            and condition_true(resource))


def deployment_ok(item):
    wanted, status = item["spec"].get("replicas", 0), item.get("status", {})
    if wanted == 0:
        return True
    return (status.get("observedGeneration") == item["metadata"]["generation"]
            and all(status.get(field, 0) == wanted
                    for field in ("replicas", "updatedReplicas", "readyReplicas", "availableReplicas")))


def statefulset_ok(item):
    wanted, status = item["spec"].get("replicas", 0), item.get("status", {})
    if wanted == 0:
        return True
    if status.get("observedGeneration") != item["metadata"]["generation"] or status.get("readyReplicas", 0) != wanted:
        return False
    # OnDelete keeps old pods until someone deletes them; that is the manifest's choice.
    return (item["spec"].get("updateStrategy", {}).get("type") == "OnDelete"
            or status.get("currentRevision") == status.get("updateRevision"))


def daemonset_ok(item):
    status = item.get("status", {})
    wanted = status.get("desiredNumberScheduled", 0)
    if status.get("observedGeneration") != item["metadata"]["generation"] or status.get("numberReady", 0) != wanted:
        return False
    return (item["spec"].get("updateStrategy", {}).get("type") == "OnDelete"
            or status.get("updatedNumberScheduled", 0) == wanted)


def hibernated(cluster):
    return cluster["metadata"].get("annotations", {}).get(HIBERNATION) == "on"


def cluster_ok(cluster):
    status = cluster.get("status", {})
    return hibernated(cluster) or (status.get("phase") == "Cluster in healthy state"
                                   and status.get("readyInstances") == cluster["spec"].get("instances"))


def volume_ok(volume):
    status = volume.get("status", {})
    return status.get("state") == "detached" or status.get("robustness") == "healthy"


HEALTH = (
    ("kustomization", "/apis/kustomize.toolkit.fluxcd.io/v1/kustomizations", reconciled),
    ("helmrelease", "/apis/helm.toolkit.fluxcd.io/v2/helmreleases", reconciled),
    ("deployment", "/apis/apps/v1/deployments", deployment_ok),
    ("statefulset", "/apis/apps/v1/statefulsets", statefulset_ok),
    ("daemonset", "/apis/apps/v1/daemonsets", daemonset_ok),
    ("database", "/apis/postgresql.cnpg.io/v1/clusters", cluster_ok),
    ("volume", VOLUMES, volume_ok),
    ("node", "/api/v1/nodes", condition_true),
)


def health(get):
    """(unhealthy objects, whether someone has stopped a workload on purpose)."""
    unhealthy, maintenance = [], False
    for kind, path, ok in HEALTH:
        for item in get(path)["items"]:
            meta = item["metadata"]
            annotations = meta.get("annotations", {})
            if MIGRATION_MARK in annotations or (kind == "database" and hibernated(item)):
                maintenance = True
            if not ok(item):
                unhealthy.append(f"{kind} {meta.get('namespace', '-')}/{meta['name']}")
    return unhealthy, maintenance


def metrics_query(expression):
    with urlopen(f"{METRICS}/api/v1/query?query={quote(expression)}", timeout=10) as response:
        return json.load(response)["data"]["result"]


def broken(query=None):
    """What the sensors call broken right now, or None when that cannot be known."""
    query = query or metrics_query
    try:
        if not query("homelab:sensors_up"):
            return None
        return {f"{m.get('namespace', '-')}/{m.get('target', '-')} {m.get('signal', '-')}"
                for m in (series["metric"] for series in query("homelab:broken"))}
    except (OSError, ValueError, KeyError):
        return None


def applications(policy):
    return [line.split()[0] for line in policy["data"]["applications"].splitlines()
            if line.strip() and not line.lstrip().startswith("#")]


def parse_time(text):
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def stale_recovery_points(get, now):
    """Applications without a validated recovery point from this night.

    A recovery-point Workflow succeeds only when its restore test passed.
    """
    policy = get("/api/v1/namespaces/backup-system/configmaps/recovery-policy")
    fresh = set()
    for workflow in get("/apis/argoproj.io/v1alpha1/namespaces/backup-system/workflows")["items"]:
        status, spec = workflow.get("status", {}), workflow.get("spec", {})
        if (spec.get("workflowTemplateRef", {}).get("name") != "recovery-point"
                or status.get("phase") != "Succeeded" or not status.get("finishedAt")
                or now - parse_time(status["finishedAt"]) > POINT_MAX_AGE):
            continue
        fresh.update(p.get("value") for p in spec.get("arguments", {}).get("parameters", [])
                     if p.get("name") == "application")
    wanted = applications(policy)
    # An empty policy must not read as "everything is covered".
    return [name for name in wanted if name not in fresh] if wanted else ["(recovery-policy lists no application)"]


def blockers(update, get, now):
    """Why this update must not merge right now; empty when it may."""
    unhealthy, maintenance = health(get)
    if maintenance:
        return "a maintenance run has stopped a workload"
    if unhealthy:
        return f"the cluster is not healthy: {', '.join(unhealthy[:5])}"
    if update.window:
        if not in_window(now):
            return "outside the maintenance window"
        # The one-off move of the strict-local volumes stops databases in this same window.
        if any(volume.get("spec", {}).get("dataLocality") == "strict-local" for volume in get(VOLUMES)["items"]):
            return "the strict-local volume migration has not finished"
        if stale := stale_recovery_points(get, now):
            return f"no fresh recovery point for {', '.join(stale)}"
    return ""


def applied(revision, get):
    for name in ("flux-system", "operators-ready", "config"):
        item = get(f"{FLUX}/{name}")
        if not reconciled(item) or item.get("status", {}).get("lastAppliedRevision") != f"ops/talos_linux@sha1:{revision}":
            return False
    return True


# A rollout restarts pods one after another, so one healthy reading proves little: the cluster
# has to stay healthy for this many readings in a row, POLL seconds apart.
SETTLE = 6
POLL = 20
TIMEOUT = 600


def verify(revision, get, timeout=TIMEOUT, sleep=None, clock=None, extra=None):
    """(verdict, unhealthy). True: applied and healthy. False: not by the deadline.

    None: a maintenance run stopped a workload meanwhile, so nothing can be concluded and
    nothing may be reverted; a later run judges it again.
    """
    sleep, clock = sleep or time.sleep, clock or time.monotonic
    deadline, streak, unhealthy = clock() + timeout, 0, []
    while True:
        try:
            unhealthy, maintenance = health(get)
            unhealthy = unhealthy + (extra() if extra else [])
            settled = applied(revision, get) and not unhealthy
        except OSError as exc:
            # The update may be what broke the API server's reachability; keep reading
            # until the deadline instead of giving up without a verdict.
            unhealthy, maintenance, settled = [f"API unreachable: {exc}"], False, False
        if maintenance:
            return None, unhealthy
        streak = streak + 1 if settled else 0
        if streak >= SETTLE:
            return True, []
        if clock() >= deadline:
            return False, unhealthy or ["Flux has not applied the revision"]
        sleep(POLL)
