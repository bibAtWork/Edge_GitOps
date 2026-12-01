#!/usr/bin/env python3
"""Require successful GitHub Actions runs for the exact Renovate PR head."""

import argparse
from fnmatch import fnmatchcase
import json
import re
import subprocess
import time
from urllib.parse import urlencode

from scripts.ci.renovate_rollout import BRANCH, REPO, review_reason


WORKFLOW_DIR = ".github/workflows/"
ALWAYS = {"gitops-lint.yml", "kubeconform.yml", "gitleaks.yml", "opa-log-mask.yml"}
PATH_SCOPED = {
    "flux-image-signatures.yml": (
        "cluster/overlays/1-node/flux-system/gotk-components.yaml",
        "cluster/base/infrastructure/19-kyverno/policies/verify-flux-images.yaml",
        WORKFLOW_DIR + "flux-image-signatures.yml",
    ),
    "rbac-guardrail.yml": ("policy/*", "cluster/base/infrastructure/26-keycloak/rbac-groups.json",
                          WORKFLOW_DIR + "rbac-guardrail.yml"),
    "talos-image-check.yml": (
        "cluster/overlays/*/talos-machineconfigs/*",
        "cluster/base/infrastructure/15-system-upgrade-controller/*",
        WORKFLOW_DIR + "talos-image-check.yml",
        "scripts/ci/common.py", "scripts/ci/talos_pins.py", "scripts/ci/version_pins.py",
        "scripts/ci/kubelet_node_ip.py", "scripts/ci/kustomize_replacements.py",
        "scripts/ci/upgrade_window_collision.py",
    ),
}
INTERRUPTED = {"cancelled", "timed_out", "startup_failure", "stale"}


def required_workflows(files):
    return ALWAYS | {name for name, patterns in PATH_SCOPED.items()
                     if any(fnmatchcase(path, pattern) for path in files for pattern in patterns)}


def current_runs(runs, workflows, number, head):
    """Use the latest run for each workflow and the current attempt of that run."""
    latest = {}
    for run in runs:
        if run.get("event") != "pull_request" or run.get("head_sha") != head:
            continue
        if (run.get("head_repository") or {}).get("full_name", "").lower() != REPO.lower():
            continue
        if not any(pr.get("number") == number and pr.get("base", {}).get("ref") == BRANCH
                   and pr.get("head", {}).get("sha") == head for pr in run.get("pull_requests", [])):
            continue
        path = run.get("path", "")
        if not path.startswith(WORKFLOW_DIR):
            continue
        name = path.removeprefix(WORKFLOW_DIR)
        if name not in workflows:
            continue
        if name not in latest or (run["id"], run["run_attempt"]) > (
            latest[name]["id"], latest[name]["run_attempt"]
        ):
            latest[name] = run
    return latest


def assessment(workflows, latest):
    waiting, failed, interrupted = {}, {}, {}
    for name in sorted(workflows):
        run = latest.get(name)
        if run is None or run.get("status") != "completed":
            waiting[name] = run.get("status") if run else "missing"
        elif run.get("conclusion") != "success":
            conclusion = run.get("conclusion") or "unknown"
            if conclusion in INTERRUPTED and run.get("run_attempt") == 1:
                interrupted[name] = run["id"]
            else:
                failed[name] = conclusion
    return waiting, failed, interrupted


def git_hub(*args):
    return subprocess.run(("gh", *args), check=True, capture_output=True, text=True, timeout=45).stdout


def pr_state(number):
    fields = "author,baseRefName,baseRefOid,headRefName,headRefOid,isCrossRepository,isDraft,labels,state"
    return json.loads(git_hub("pr", "view", str(number), "-R", REPO, "--json", fields))


def require_same_pr(number, head, base, reviewed_chart=False):
    pr = pr_state(number)
    blocked = review_reason(pr, reviewed_chart)
    if blocked:
        raise SystemExit(f"Merge blocked: {blocked}")
    if pr["state"] != "OPEN" or pr["headRefOid"] != head or pr["baseRefOid"] != base:
        raise SystemExit("Merge blocked: the PR state, head or target branch changed")
    return pr


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pr", type=int, required=True)
    parser.add_argument("--head", required=True)
    parser.add_argument("--base", required=True, help="Exact target branch head examined by the scan")
    parser.add_argument("--wait", type=int, default=0, metavar="SECONDS")
    parser.add_argument("--retry-interrupted", action="store_true")
    parser.add_argument("--reviewed-chart", action="store_true", help="Require a manual-review chart candidate")
    args = parser.parse_args()
    if any(not re.fullmatch(r"[0-9a-f]{40}", value) for value in (args.head, args.base)):
        parser.error("head and base must be full commit SHAs")

    pr = require_same_pr(args.pr, args.head, args.base, args.reviewed_chart)
    files = json.loads(git_hub("api", "--paginate", "--slurp",
                              f"repos/{REPO}/pulls/{args.pr}/files?per_page=100"))
    changed = {path for page in files for item in page
               for path in (item["filename"], item.get("previous_filename")) if path}
    if not changed:
        raise SystemExit("Merge blocked: no changed files returned")
    workflows = required_workflows(changed)
    query = urlencode({"event": "pull_request", "head_sha": args.head,
                       "branch": pr["headRefName"], "per_page": 100})
    deadline = time.monotonic() + max(args.wait, 0)
    restarted = set()
    while True:
        pages = json.loads(git_hub("api", "--paginate", "--slurp", f"repos/{REPO}/actions/runs?{query}"))
        latest = current_runs((run for page in pages for run in page["workflow_runs"]),
                              workflows, args.pr, args.head)
        waiting, failed, interrupted = assessment(workflows, latest)
        print(json.dumps({"pr": args.pr, "head": args.head, "waiting": waiting, "failed": failed,
                          "interrupted": interrupted}), flush=True)
        if not (waiting or failed or interrupted):
            require_same_pr(args.pr, args.head, args.base, args.reviewed_chart)
            return 0
        if failed or (interrupted and not args.retry_interrupted):
            return 1
        if interrupted:
            require_same_pr(args.pr, args.head, args.base, args.reviewed_chart)
            for run_id in set(interrupted.values()) - restarted:
                git_hub("run", "rerun", str(run_id), "-R", REPO)
                restarted.add(run_id)
                print(f"Restarted interrupted workflow {run_id}; waiting for success.", flush=True)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return 1
        time.sleep(min(15, remaining))


if __name__ == "__main__":
    raise SystemExit(main())
