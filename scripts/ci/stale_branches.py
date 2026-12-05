#!/usr/bin/env python3
"""Report stale remote branches whose commits are already merged.

Squash-merged PRs are recognized by their exact head SHA. Open PRs, recent
branches, and branches with unmerged work remain visible for review.
Candidates are printed with their observed head SHA.

Usage: stale_branches.py [--days 30] [--repo owner/name]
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
CANDIDATE_ANCESTRY = "candidate: tip is merged into a base branch"
CANDIDATE_PR = "candidate: tip is the head of a merged PR"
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
        return CANDIDATE_ANCESTRY
    if any(p["merged"] and p["head_sha"] == tip for p in prs):
        return CANDIDATE_PR
    if any(p["merged"] for p in prs):
        return REVIEW_LATER
    if prs:
        return REVIEW_CLOSED
    return REVIEW_NO_PR


def is_candidate(category):
    return category in (CANDIDATE_ANCESTRY, CANDIDATE_PR)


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
        groups.setdefault(category, []).append((name, sha))

    for category, branches in sorted(groups.items()):
        print(f"{len(branches):4}  {category}")
        if not category.startswith("keep"):
            for name, sha in branches:
                print(f"        {sha}  {name}")

    count = sum(len(branches) for category, branches in groups.items() if is_candidate(category))
    print(f"\n{count} stale branches are eligible for manual review.")


if __name__ == "__main__":
    main()
