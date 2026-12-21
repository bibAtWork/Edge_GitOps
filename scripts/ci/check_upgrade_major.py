#!/usr/bin/env python3
"""Refuse a Talos or Kubernetes major step in an automatically merged update.

Renovate adds its labels through separate events, so the versions are read directly: a major
step must not slip through before its major-update label arrives.
"""

import argparse
import re
import subprocess
import sys
from pathlib import Path


VERSIONS = "cluster/base/infrastructure/15-system-upgrade-controller/config/versions.env"
KEYS = ("TALOS_VERSION", "KUBERNETES_VERSION")


def version(text, key):
    found = re.search(rf"^{key}=v(\d+)\.(\d+)\.(\d+)\s*$", text, re.MULTILINE)
    return tuple(map(int, found.groups())) if found else None


def refusals(before, after):
    """Why the step from `before` to `after` needs a person; empty when it does not."""
    problems = []
    for key in KEYS:
        old, new = version(before, key), version(after, key)
        if old is None or new is None:
            problems.append(f"{key} is missing or not a plain version")
        elif new[0] != old[0]:
            problems.append(f"{key} changes major version")
    return problems


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True, help="Revision the update is compared with")
    args = parser.parse_args()
    before = subprocess.run(["git", "show", f"{args.base}:{VERSIONS}"], check=True,
                            capture_output=True, text=True).stdout
    problems = refusals(before, Path(VERSIONS).read_text(encoding="utf-8"))
    for problem in problems:
        print(f"{problem}; manual review required")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
