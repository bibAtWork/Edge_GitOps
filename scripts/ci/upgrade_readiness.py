#!/usr/bin/env python3
"""Hold a new Talos or Kubernetes minor until it has matured or is safer than what is pinned.

An update that moves TALOS_VERSION or KUBERNETES_VERSION to a new minor passes when
that minor line is MATURITY_DAYS old, or when the proposed release has a lower CVE
score than the pinned one. Patch releases pass at once.

The age counts from the line's first release, x.y.0: counting from the proposed
patch would start over with every patch, and a line that patches more often than
that would never pass.

The CVE score is the image gate's: the highest CVSS among CRITICAL and HIGH
findings. Kubernetes is scanned as the images this cluster runs; Talos as the
package list SideroLabs publishes with each release, plus its security advisories.
Trivy matches only the Go binaries in that list: a kernel vulnerability counts
only once SideroLabs publishes an advisory for it.
A score that cannot be established never counts as lower, so only age can then
pass the update.
"""

import argparse
import datetime as dt
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_upgrade_major import VERSIONS, version  # noqa: E402
from common import ROOT, fetch, git_show, github_headers  # noqa: E402

MATURITY_DAYS = 30
RELEASES = {"TALOS_VERSION": "siderolabs/talos", "KUBERNETES_VERSION": "kubernetes/kubernetes"}
KUBERNETES_IMAGES = ("registry.k8s.io/kube-apiserver", "registry.k8s.io/kube-controller-manager",
                     "registry.k8s.io/kube-scheduler", "ghcr.io/siderolabs/kubelet")
SBOM = "https://github.com/siderolabs/talos/releases/download/{tag}/talos-amd64.spdx.json"
ADVISORIES = "https://api.github.com/repos/siderolabs/talos/security-advisories?per_page=100"
SEVERITY_SCORE = {"critical": 9.0, "high": 7.0}


def tag(parts):
    return "v" + ".".join(str(part) for part in parts)


def new_minors(before, after):
    """(key, old tag, new tag) for every pin that moves to a later minor line."""
    moved = []
    for key in RELEASES:
        old, new = version(before, key), version(after, key)
        if old is None or new is None:
            raise ValueError(f"{key} is missing or not a plain version")
        if new[:2] > old[:2]:
            moved.append((key, tag(old), tag(new)))
    return moved


def minor_line_age(key, proposed, now, fetch_fn=fetch):
    """Days since the first release of the proposed version's minor line."""
    first = proposed.rsplit(".", 1)[0] + ".0"
    url = f"https://api.github.com/repos/{RELEASES[key]}/releases/tags/{first}"
    status, body = fetch_fn(url, headers=github_headers())
    if status != 200:
        raise ValueError(f"Could not read the release date of {RELEASES[key]} {first} (HTTP {status})")
    published = dt.datetime.fromisoformat(json.loads(body)["published_at"].replace("Z", "+00:00"))
    return (now - published).days


def decide(age, current, candidate):
    """-> (ready, reason). Scores are None when they could not be established."""
    if age >= MATURITY_DAYS:
        return True, f"the minor line is {age} days old"
    wait = f"the minor line is {age} of {MATURITY_DAYS} days old"
    if current is None or candidate is None:
        return False, f"{wait}, and the CVE scores could not both be established"
    if candidate < current:
        return True, f"CVE score {candidate} is lower than {current} of the pinned release"
    return False, f"{wait}, and CVE score {candidate} is not lower than {current} of the pinned release"


def scan_image_score():
    """The image gate's own scan, so both use one definition of a CVE score."""
    spec = importlib.util.spec_from_file_location("pr_image_gate", ROOT / "scripts/pr-image-gate.py")
    gate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gate)
    return gate.scan_image


def kubernetes_score(release, scan):
    scores = [scan(f"{repository}:{release}") for repository in KUBERNETES_IMAGES]
    return None if any(score is None for score in scores) else max(scores)


def sbom_score(report):
    """Highest CVSS in a Trivy report of an SBOM; None when Trivy read no package from it."""
    results = report.get("Results") or []
    if not any(result.get("Packages") for result in results):
        return None
    return float(max((source.get("V3Score") or source.get("V2Score") or 0
                      for result in results
                      for finding in result.get("Vulnerabilities") or []
                      for source in (finding.get("CVSS") or {}).values()), default=0))


def scan_sbom(release, trivy, fetch_fn=fetch):
    status, body = fetch_fn(SBOM.format(tag=release), timeout=120)
    if status != 200:
        return None
    with tempfile.TemporaryDirectory() as directory:
        sbom = Path(directory) / "talos.spdx.json"
        sbom.write_bytes(body)
        try:
            result = subprocess.run([trivy, "sbom", "--format", "json", "--severity", "CRITICAL,HIGH",
                                     "--list-all-pkgs", "--quiet", str(sbom)],
                                    capture_output=True, text=True, encoding="utf-8", timeout=600)
            return sbom_score(json.loads(result.stdout)) if result.returncode == 0 else None
        except (subprocess.TimeoutExpired, OSError, ValueError):
            return None


def affects(release, vulnerable_range):
    """Talos ranges are '<1.13.3,<1.12.9': alternatives, each for its own minor line."""
    running = tuple(int(part) for part in release[1:].split("."))
    for clause in vulnerable_range.split(","):
        match = re.match(r"\s*(<=|<)\s*v?(\d+)\.(\d+)\.(\d+)", clause)
        if not match:
            continue
        limit = tuple(int(part) for part in match.groups()[1:])
        if limit[:2] == running[:2] and (running < limit or (match[1] == "<=" and running == limit)):
            return True
    return False


def advisory_score(release, advisories):
    scores = [0.0]
    for advisory in advisories:
        severity = (advisory.get("severity") or "").lower()
        if severity not in SEVERITY_SCORE:
            continue
        if any(affects(release, entry.get("vulnerable_version_range") or "")
               for entry in advisory.get("vulnerabilities") or []):
            scores.append(float((advisory.get("cvss") or {}).get("score") or SEVERITY_SCORE[severity]))
    return max(scores)


def talos_score(release, sbom_scan, advisories):
    packages = sbom_scan(release)
    if packages is None or advisories is None:
        return None
    return max(packages, advisory_score(release, advisories))


def fetch_advisories(fetch_fn=fetch):
    status, body = fetch_fn(ADVISORIES, headers=github_headers())
    advisories = json.loads(body) if status == 200 else None
    return advisories if advisories else None


def evaluate(before, after, age_of, score_of):
    """-> (lines, ready) for every new minor in the update."""
    lines, ready = [], True
    for key, old, new in new_minors(before, after):
        age = age_of(key, new)
        current, candidate = (None, None) if age >= MATURITY_DAYS else (score_of(key, old), score_of(key, new))
        passed, reason = decide(age, current, candidate)
        ready = ready and passed
        lines.append(f"{'ready' if passed else 'held'}: {key} {old} -> {new}: {reason}")
    return lines or ["ready: no new Talos or Kubernetes minor in this update"], ready


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True, help="Revision the update is compared with")
    parser.add_argument("--trivy", default="trivy")
    args = parser.parse_args()
    before = git_show(args.base, VERSIONS)
    after = (ROOT / VERSIONS).read_text(encoding="utf-8")
    scan = scan_image_score()
    now = dt.datetime.now(dt.timezone.utc)

    def score_of(key, release):
        if key == "KUBERNETES_VERSION":
            return kubernetes_score(release, lambda image: scan(image, args.trivy))
        return talos_score(release, lambda item: scan_sbom(item, args.trivy), fetch_advisories())

    try:
        lines, ready = evaluate(before, after, lambda key, new: minor_line_age(key, new, now), score_of)
    except (ValueError, KeyError) as error:
        lines, ready = [f"held: {error}"], False
    print("\n".join(lines))
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        Path(summary).open("a", encoding="utf-8").write("\n".join(f"- {line}" for line in lines) + "\n")
    if not ready:
        print("::error::Held. The daily Upgrade readiness workflow evaluates it again.")
    return 0 if ready else 1


if __name__ == "__main__":
    sys.exit(main())
