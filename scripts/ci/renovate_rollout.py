#!/usr/bin/env python3
"""Read-only pilot for a deterministic Renovate rollout worker."""

import argparse
import json
import re
import subprocess
from pathlib import Path


REPO = "bibAtWork/Edge_GitOps"
BRANCH = "ops/talos_linux"
INVENTORIES = {"flux-system", "operators-ready", "config"}
PR_FIELDS = "number,author,baseRefName,isCrossRepository,state,labels,isDraft,mergeStateStatus,mergeCommit"


def review_reason(pr, reviewed_chart=False, reviewed_workload=False):
    author = pr.get("author") or {}
    if author.get("is_bot") is not True or author.get("login") not in {"app/renovate", "renovate[bot]"}:
        return "not a Renovate PR"
    if pr.get("baseRefName") != BRANCH or pr.get("isCrossRepository") is not False:
        return "not an update to the deployment branch from this repository"
    labels = {label["name"] for label in pr.get("labels", [])}
    if reviewed_chart and "manual-review" not in labels:
        return "chart review does not match the current labels"
    # "manual-review" marks a critical component. It no longer holds an update back: the version
    # step does, and the cluster maintainer treats data and network components with more care.
    if labels & {"major-update", "rollout-regression"}:
        return "held for human review"
    if not labels & {"minor-update", "security"}:
        return "outside the existing update policy"
    if pr.get("isDraft"):
        return "draft"
    return None


def observe(revision, inventories, deployments, targets):
    """One sample. A worker needs repeated samples before it can act."""
    expected = f"{BRANCH}@sha1:{revision}"
    if not targets:
        return "unverified", ["no explicit workload and image checks"]
    by_name = {item["metadata"]["name"]: item for item in inventories}
    waiting = []
    for name in sorted(INVENTORIES):
        entry = by_name.get(name, {})
        status = entry.get("status", {})
        ready = any(c.get("type") == "Ready" and c.get("status") == "True"
                    for c in status.get("conditions", []))
        if status.get("lastAppliedRevision") != expected or not ready:
            waiting.append(f"Flux {name} has not reported Ready at the merged revision")
    if waiting:
        return "unverified", waiting

    observed = {(item["metadata"]["namespace"], item["metadata"]["name"]): item for item in deployments}
    failures = []
    for target in targets:
        ns, workload = target["namespace"], target["deployment"]
        container, image = target["container"], target["image"]
        item = observed.get((ns, workload), {})
        spec, status = item.get("spec", {}), item.get("status", {})
        containers = spec.get("template", {}).get("spec", {}).get("containers", [])
        images = {definition["name"]: definition["image"] for definition in containers}
        desired = spec.get("replicas", 0)
        name = f"{ns}/{workload}"
        if images.get(container) != image:
            failures.append(f"{name}/{container} does not declare the expected image")
        elif (status.get("observedGeneration") != item["metadata"].get("generation") or desired < 1
              or any(status.get(field, 0) != desired for field in
                     ("replicas", "updatedReplicas", "readyReplicas", "availableReplicas"))):
            failures.append(f"{name} has not completed its rollout")
    return ("rollout_not_ready", failures) if failures else ("rollout_ready", [])


def read_json(*args):
    return json.loads(subprocess.run(args, check=True, capture_output=True, text=True, timeout=30).stdout)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--context", required=True)
    parser.add_argument("--pr", type=int, help="Observe the exact merge of a Renovate PR")
    parser.add_argument("--targets", type=Path, help="JSON array of expected namespace/deployment/container/image values")
    args = parser.parse_args()
    if args.pr is None:
        pull_requests = read_json("gh", "pr", "list", "-R", REPO, "--base", BRANCH, "--state", "open",
                                  "--author", "app/renovate", "--limit", "100", "--json", PR_FIELDS)
        for pr in pull_requests:
            reason = review_reason(pr)
            if reason == "not a Renovate PR":
                continue
            print(json.dumps({"pr": pr["number"], "policy": reason or "eligible for Trivy evaluation",
                              "github_merge_state": pr.get("mergeStateStatus")}))
        return

    pr = read_json("gh", "pr", "view", str(args.pr), "-R", REPO, "--json", PR_FIELDS)
    revision = (pr.get("mergeCommit") or {}).get("oid")
    reason = review_reason(pr)
    if reason or pr.get("state") != "MERGED" or not re.fullmatch(r"[0-9a-f]{40}", revision or ""):
        parser.error(reason or "the PR has no exact merge revision")
    if not args.targets:
        parser.error("--targets is required to assess a merged PR")
    targets = json.loads(args.targets.read_text(encoding="utf-8"))
    if not isinstance(targets, list) or not targets or any(
        not isinstance(target, dict) or any(not isinstance(target.get(key), str) or not target[key]
                                            for key in ("namespace", "deployment", "container", "image"))
        for target in targets
    ):
        parser.error("--targets must contain at least one complete workload and image check")
    kubectl = ("kubectl", "--context", args.context, "--request-timeout=20s")
    inventories = read_json(*kubectl, "-n", "flux-system", "get", "kustomizations", "-o", "json")["items"]
    deployments = [read_json(*kubectl, "-n", ns, "get", "deployment", name, "-o", "json")
                   for ns, name in sorted({(target["namespace"], target["deployment"]) for target in targets})]
    result, reasons = observe(revision, inventories, deployments, targets)
    print(json.dumps({"pr": args.pr, "revision": revision, "result": result, "reasons": reasons}))
    return 0 if result == "rollout_ready" else 1


if __name__ == "__main__":
    raise SystemExit(main())
