"""Shared selection of workflows for a Renovate PR's exact head."""

from fnmatch import fnmatchcase


WORKFLOW_DIR = ".github/workflows/"
WORKLOAD_REVIEW = "renovate-workload-review.yml"
INFRASTRUCTURE = "cluster/base/infrastructure"
WORKLOAD_PROFILES = {
    "external-dns": frozenset({f"{INFRASTRUCTURE}/08-external-dns/helmrelease.yaml"}),
    "aws-cli": frozenset({f"{INFRASTRUCTURE}/01-seaweedfs/bucket-init-job.yaml"}),
    "local-path": frozenset({f"{INFRASTRUCTURE}/00-local-path-provisioner/local-path-provisioner.yaml"}),
    "keycloak": frozenset({f"{INFRASTRUCTURE}/26-keycloak/config-cli-job.yaml"}),
    "node-exporter": frozenset({f"{INFRASTRUCTURE}/35-node-exporter/helmrelease.yaml"}),
    "zot": frozenset({f"{INFRASTRUCTURE}/12-zot/operator/helmrelease.yaml"}),
    "dagster": frozenset({"cluster/base/applications/lakehouse/dagster.yaml"}),
    "otel": frozenset({
        f"{INFRASTRUCTURE}/03-otel-collector/daemonset.yaml",
        f"{INFRASTRUCTURE}/03-otel-collector/gateway-deployment.yaml",
    }),
}
ALWAYS = {"gitops-lint.yml", "kubeconform.yml", "gitleaks.yml", "opa-log-mask.yml"}
PATH_SCOPED = {
    "flux-image-signatures.yml": (
        "cluster/overlays/1-node/flux-system/gotk-components.yaml",
        "cluster/base/infrastructure/19-kyverno/policies/verify-flux-images.yaml",
        WORKFLOW_DIR + "flux-image-signatures.yml",
    ),
    "rbac-guardrail.yml": (
        "policy/*", "cluster/base/infrastructure/26-keycloak/rbac-groups.json",
        WORKFLOW_DIR + "rbac-guardrail.yml",
    ),
    WORKLOAD_REVIEW: (
        WORKFLOW_DIR + WORKLOAD_REVIEW,
        *(path for paths in WORKLOAD_PROFILES.values() for path in sorted(paths)),
    ),
    "talos-image-check.yml": (
        "cluster/overlays/*/talos-machineconfigs/*",
        "cluster/base/infrastructure/15-system-upgrade-controller/*",
        WORKFLOW_DIR + "talos-image-check.yml",
        "scripts/ci/common.py", "scripts/ci/talos_pins.py", "scripts/ci/version_pins.py",
        "scripts/ci/kubelet_node_ip.py", "scripts/ci/kustomize_replacements.py",
        "scripts/ci/upgrade_window_collision.py",
    ),
}


def workload_profile(paths):
    return next((profile for profile, allowed in WORKLOAD_PROFILES.items() if paths == allowed), None)


def required_workflows(files):
    return ALWAYS | {name for name, patterns in PATH_SCOPED.items()
                     if any(fnmatchcase(path, pattern) for path in files for pattern in patterns)}


def matching_runs(runs, workflows, repo, branch, number, head):
    for run in runs:
        if run.get("event") != "pull_request" or run.get("head_sha") != head:
            continue
        if (run.get("head_repository") or {}).get("full_name", "").casefold() != repo.casefold():
            continue
        if not any(pr.get("number") == number and pr.get("base", {}).get("ref") == branch
                   and pr.get("head", {}).get("sha") == head for pr in run.get("pull_requests", [])):
            continue
        path = run.get("path", "")
        if path.startswith(WORKFLOW_DIR) and (name := path.removeprefix(WORKFLOW_DIR)) in workflows:
            yield name, run


def latest_runs(runs):
    """Return the latest run for each workflow and the current attempt of that run."""
    latest = {}
    for name, run in runs:
        if name not in latest or (run["id"], run["run_attempt"]) > (
            latest[name]["id"], latest[name]["run_attempt"]
        ):
            latest[name] = run
    return latest
