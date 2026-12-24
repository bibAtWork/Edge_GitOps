#!/usr/bin/env python3
"""Run the CVE gate again for every open update of the Talos or Kubernetes pins.

The gate holds a young minor until it matures or its CVE score drops. Neither
change raises a GitHub event, so a daily run repeats the gate. A passing gate
attests the commit as before, and the merge agent takes it from there.
"""

import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_upgrade_major import VERSIONS  # noqa: E402

BRANCH = "ops/talos_linux"
GATE = "trivy-automerge.yml"


def upgrade_heads(pulls):
    """(number, head) of the open Renovate updates that change the version pins."""
    return [(pull["number"], pull["headRefOid"]) for pull in pulls
            if not pull["isDraft"] and pull["author"]["login"] in ("app/renovate", "renovate[bot]", "renovate")
            and any(file["path"] == VERSIONS for file in pull["files"])]


def run_to_repeat(runs):
    """The newest gate run that decided something, if it decided to hold."""
    decided = [run for run in runs if run["conclusion"] not in ("skipped", "cancelled")]
    if not decided:
        return None
    latest = max(decided, key=lambda run: run["createdAt"])
    return latest["databaseId"] if latest["conclusion"] == "failure" else None


def gh(*args):
    return subprocess.run(["gh", *args], check=True, capture_output=True, text=True, encoding="utf-8").stdout


def main():
    pulls = json.loads(gh("pr", "list", "--base", BRANCH, "--state", "open", "--limit", "200",
                          "--json", "number,headRefOid,isDraft,author,files"))
    failed = 0
    for number, head in upgrade_heads(pulls):
        runs = json.loads(gh("run", "list", "--workflow", GATE, "--commit", head, "--limit", "50",
                             "--json", "databaseId,conclusion,createdAt"))
        run = run_to_repeat(runs)
        if run is None:
            print(f"#{number}: the gate is not holding it")
            continue
        try:
            gh("run", "rerun", str(run))
            print(f"#{number}: evaluating again (run {run})")
        except subprocess.CalledProcessError as error:
            # A run older than GitHub's re-run limit cannot repeat; a rebase starts a new one.
            print(f"::error::#{number}: could not repeat run {run}: {error.stderr.strip()}")
            failed = 1
    return failed


if __name__ == "__main__":
    sys.exit(main())
