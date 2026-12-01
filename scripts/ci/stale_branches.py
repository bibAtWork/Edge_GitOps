#!/usr/bin/env python3
"""Find (and optionally delete) remote branches whose work is already merged.

The repo squash-merges, so "is the tip an ancestor of the base" misses most merged
branches; a branch is also safe when its tip is exactly the head commit of a merged
pull request. Anything with an open PR, anything touched in the last 30 days, and
anything whose work cannot be shown to be merged is kept, and the last group is
listed for a human rather than deleted.

Dry run by default. --delete (or STALE_BRANCHES_DELETE=true) removes the DELETE
class through the GitHub API; it never touches the default branch, a protected
branch, or this check's own inputs.

Usage: stale_branches.py [--delete] [--days 30] [--repo owner/name]
"""
import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import ROOT  # noqa: E402

REPO = "bibAtWork/Edge_GitOps"
NEVER = {"HEAD", "origin", "main", "ops/talos_linux"}

KEEP_OPEN = "keep: open PR"
KEEP_RECENT = "keep: recent"
DELETE_ANCESTRY = "delete: tip is merged into a base branch"
DELETE_PR = "delete: tip is the head of a merged PR"
REVIEW_LATER = "review: has commits after its merged PR"
REVIEW_CLOSED = "review: only closed, unmerged PRs"
REVIEW_NO_PR = "review: no PR and not merged"


def classify(branch, tip, age_days, prs, merged_into_base, days=30):
    """-> a category constant. `prs` are this repo's PRs whose head is the branch.

    Each PR is a dict with state ("open"/"closed"), merged (bool) and head_sha.
    Order matters: an open PR always wins, and anything recent is kept before
    merge state is even considered.
    """
    if branch in NEVER:
        return KEEP_OPEN
    if any(p["state"] == "open" for p in prs):
        return KEEP_OPEN
    if age_days <= days:
        return KEEP_RECENT
    if merged_into_base:
        return DELETE_ANCESTRY
    if any(p["merged"] and p["head_sha"] == tip for p in prs):
        return DELETE_PR
    if any(p["merged"] for p in prs):
        return REVIEW_LATER
    if prs:
        return REVIEW_CLOSED
    return REVIEW_NO_PR


def deletable(category):
    return category.startswith("delete:")


def gh_json(*args):
    out = subprocess.run(["gh", "api", *args], capture_output=True, text=True)
    if out.returncode != 0:
        sys.exit(f"::error::gh api {' '.join(args)} failed: {out.stderr.strip()}")
    return out.stdout


def load_prs(repo):
    """{head branch: [pr, ...]} for PRs whose head lives in this repo (not forks)."""
    text = gh_json(f"repos/{repo}/pulls?state=all&per_page=100", "--paginate", "--jq",
                   '.[] | select(.head.repo.full_name == "' + repo + '") | '
                   '{ref: .head.ref, state: .state, merged: (.merged_at != null), head_sha: .head.sha}')
    prs = {}
    for line in text.splitlines():
        if line.strip():
            row = json.loads(line)
            prs.setdefault(row.pop("ref"), []).append(row)
    return prs


def is_ancestor(sha, base):
    return subprocess.run(["git", "merge-base", "--is-ancestor", sha, f"origin/{base}"],
                          cwd=ROOT).returncode == 0


def remote_branches():
    out = subprocess.run(
        ["git", "for-each-ref", "--format=%(refname:short)|%(committerdate:unix)|%(objectname)",
         "refs/remotes/origin"], cwd=ROOT, capture_output=True, text=True, check=True).stdout
    for line in out.splitlines():
        name, ts, sha = line.split("|")
        yield name.removeprefix("origin/"), int(ts), sha


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--delete", action="store_true",
                        default=os.environ.get("STALE_BRANCHES_DELETE") == "true")
    parser.add_argument("--days", type=int, default=30)
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", REPO))
    args = parser.parse_args()

    protected = {b["name"] for b in map(json.loads, gh_json(
        f"repos/{args.repo}/branches?protected=true&per_page=100", "--paginate",
        "--jq", ".[] | {name: .name}").splitlines())}
    prs = load_prs(args.repo)
    now = time.time()
    groups = {}
    for name, ts, sha in remote_branches():
        if name in protected:
            continue
        merged = is_ancestor(sha, "ops/talos_linux") or is_ancestor(sha, "main")
        category = classify(name, sha, (now - ts) / 86400, prs.get(name, []), merged, args.days)
        groups.setdefault(category, []).append(name)

    for category in sorted(groups):
        print(f"{len(groups[category]):4}  {category}")
        if not deletable(category) and not category.startswith("keep"):
            for name in groups[category]:
                print(f"        {name}")
    doomed = [n for c, names in groups.items() if deletable(c) for n in names]
    if not args.delete:
        print(f"\ndry run: {len(doomed)} branches would be deleted (--delete to do it)")
        return
    failed = 0
    for name in doomed:
        result = subprocess.run(["gh", "api", "-X", "DELETE", f"repos/{args.repo}/git/refs/heads/{name}"],
                                capture_output=True, text=True)
        if result.returncode:
            failed += 1
            print(f"::warning::could not delete {name}: {result.stderr.strip()}")
    print(f"deleted {len(doomed) - failed} of {len(doomed)} branches")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
