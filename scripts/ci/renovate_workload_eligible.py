#!/usr/bin/env python3
"""Report whether a Renovate PR's diff qualifies as an approved workload update."""

import argparse
import json
import os

from scripts.ci.renovate_ci import git_hub
from scripts.ci.renovate_rollout import REPO
from scripts.ci.renovate_workload_policy import workload_update


def pull_request_files(number):
    pages = json.loads(git_hub("api", "--paginate", "--slurp", f"repos/{REPO}/pulls/{number}/files?per_page=100"))
    return [item for page in pages for item in page]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pr", type=int, required=True)
    args = parser.parse_args()
    update = workload_update(pull_request_files(args.pr))
    result = f"eligible={'true' if update else 'false'}\nprofile={update.profile if update else ''}\n"
    print(result, end="")
    if output := os.environ.get("GITHUB_OUTPUT"):
        with open(output, "a", encoding="utf-8") as handle:
            handle.write(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
