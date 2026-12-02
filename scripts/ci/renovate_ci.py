#!/usr/bin/env python3
"""Require successful GitHub Actions runs for the exact Renovate PR head."""

import argparse
import json
import re
import subprocess
import time
from urllib.parse import urlencode

from scripts.ci.renovate_rollout import BRANCH, REPO, review_reason
from scripts.ci.renovate_workflows import latest_runs, matching_runs, required_workflows


INTERRUPTED = {"cancelled", "timed_out", "startup_failure", "stale"}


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


def require_same_pr(number, head, base, reviewed_chart=False, reviewed_workload=False):
    pr = pr_state(number)
    blocked = review_reason(pr, reviewed_chart, reviewed_workload)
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
    parser.add_argument("--reviewed-workload", action="store_true", help="Verify CI for an approved workload")
    args = parser.parse_args()
    if any(not re.fullmatch(r"[0-9a-f]{40}", value) for value in (args.head, args.base)):
        parser.error("head and base must be full commit SHAs")

    pr = require_same_pr(args.pr, args.head, args.base, args.reviewed_chart, args.reviewed_workload)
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
        runs = (run for page in pages for run in page["workflow_runs"])
        latest = latest_runs(matching_runs(runs, workflows, REPO, BRANCH, args.pr, args.head))
        waiting, failed, interrupted = assessment(workflows, latest)
        print(json.dumps({"pr": args.pr, "head": args.head, "waiting": waiting, "failed": failed,
                          "interrupted": interrupted}), flush=True)
        if not (waiting or failed or interrupted):
            require_same_pr(args.pr, args.head, args.base, args.reviewed_chart, args.reviewed_workload)
            return 0
        if failed or (interrupted and not args.retry_interrupted):
            return 1
        if interrupted:
            require_same_pr(args.pr, args.head, args.base, args.reviewed_chart, args.reviewed_workload)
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
