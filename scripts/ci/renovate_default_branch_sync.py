#!/usr/bin/env python3
"""Fail when the default branch's renovate.json differs from this branch's.

Renovate reads its configuration from the repository's DEFAULT branch (`main`),
not from `ops/talos_linux`, the branch Flux deploys. A manager or package rule
added only here never takes effect: the Longhorn image fallback, the Grafana
chart manager and the kuberlr-kubectl manager sat in exactly that state while
the Renovate dashboard showed no tracking for them.

Compared as parsed JSON, so whitespace and key order never matter. Fails closed:
if the reference file cannot be read or parsed, that is a failure, not a pass.

Usage: renovate_default_branch_sync.py [--ref origin/main]
"""
import argparse
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def describe(manager):
    return json.dumps(manager, sort_keys=True)


def differences(branch, default):
    """Human-readable list of differences; empty when the configs are equal."""
    out = []
    for key in sorted(set(branch) | set(default)):
        if branch.get(key) == default.get(key):
            continue
        mine, theirs = branch.get(key), default.get(key)
        if isinstance(mine, list) and isinstance(theirs, list):
            only_here = [x for x in mine if x not in theirs]
            only_there = [x for x in theirs if x not in mine]
            out.append(f"{key}: {len(mine)} here vs {len(theirs)} on the default branch")
            out += [f"  only on this branch: {describe(x)[:160]}" for x in only_here]
            out += [f"  only on default branch: {describe(x)[:160]}" for x in only_there]
        else:
            out.append(f"{key}: differs")
    return out


def load_reference(ref):
    proc = subprocess.run(["git", "show", f"{ref}:renovate.json"], cwd=ROOT,
                          capture_output=True, text=True)
    if proc.returncode != 0:
        sys.exit(f"::error::cannot read renovate.json from '{ref}': {proc.stderr.strip()}. "
                 "The sync check cannot compare anything, so it fails rather than pass.")
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        sys.exit(f"::error::renovate.json on '{ref}' is not valid JSON: {exc}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ref", default="origin/main")
    args = parser.parse_args()
    branch = json.loads((ROOT / "renovate.json").read_text(encoding="utf-8"))
    problems = differences(branch, load_reference(args.ref))
    if problems:
        print("\n".join(problems))
        sys.exit(f"::error::renovate.json differs from {args.ref}. Renovate reads the default "
                 "branch only, so everything listed above is not in effect. Copy this branch's "
                 "renovate.json to the default branch, or make this branch the default.")
    print(f"ok    renovate.json identical to {args.ref}")


if __name__ == "__main__":
    main()
