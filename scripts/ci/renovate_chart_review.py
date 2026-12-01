#!/usr/bin/env python3
"""Verify an equivalent node-exporter chart upgrade for the cluster maintainer."""

import argparse
import re
import subprocess
import tempfile
from copy import deepcopy
from pathlib import Path

import yaml


MANIFEST = "cluster/base/infrastructure/35-node-exporter/helmrelease.yaml"
VERSIONS = "cluster/base/infrastructure/15-system-upgrade-controller/config/versions.env"
REPOSITORY = "https://prometheus-community.github.io/helm-charts"
VERSION = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
RENDERED = {("DaemonSet", "node-exporter"), ("Service", "node-exporter"),
            ("ServiceAccount", "node-exporter")}


def chart_version(release):
    return release["spec"]["chart"]["spec"]["version"]


def validate_upgrade(previous, proposed):
    current, candidate = chart_version(previous), chart_version(proposed)
    if not VERSION.fullmatch(current) or not VERSION.fullmatch(candidate):
        raise ValueError("Chart versions must be stable releases")
    old, new = (tuple(map(int, version.split("."))) for version in (current, candidate))
    if old[0] != new[0] or new <= old:
        raise ValueError("The reviewed rollout supports same-major forward upgrades")
    updated = deepcopy(previous)
    updated["spec"]["chart"]["spec"]["version"] = candidate
    if updated != proposed:
        raise ValueError("The PR changes more than the chart version")
    return candidate


def without_version_labels(metadata):
    labels = metadata.get("labels", {})
    labels.pop("helm.sh/chart", None)
    labels.pop("app.kubernetes.io/version", None)


def normalize(rendered):
    manifest = {}
    for doc in yaml.safe_load_all(rendered):
        if not doc:
            continue
        key = (doc["kind"], doc["metadata"]["name"])
        if key not in RENDERED or key in manifest:
            raise ValueError("Unexpected or duplicate chart object")
        without_version_labels(doc["metadata"])
        if doc["kind"] == "DaemonSet":
            without_version_labels(doc["spec"]["template"]["metadata"])
        manifest[key] = doc
    if manifest.keys() != RENDERED:
        raise ValueError("The chart did not render every expected object")
    return manifest


def run(*command):
    return subprocess.run(command, check=True, capture_output=True, timeout=120,
                          encoding="utf-8").stdout


def render(release, kube_version):
    with tempfile.TemporaryDirectory() as tmp:
        values = Path(tmp) / "values.yaml"
        values.write_text(yaml.safe_dump(release["spec"]["values"]), encoding="utf-8")
        return normalize(run(
            "helm", "template", "node-exporter", "prometheus-node-exporter", "--repo", REPOSITORY,
            "--namespace", "monitoring-agents", "--version", chart_version(release),
            "--values", str(values), "--include-crds", "--skip-tests", "--is-upgrade",
            "--kube-version", kube_version,
        ))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True)
    parser.add_argument("--head", required=True)
    args = parser.parse_args()
    if any(not re.fullmatch(r"[a-f0-9]{40}", value) for value in (args.base, args.head)):
        parser.error("Expected exact Git revisions")
    files = run("git", "diff", "--name-only", f"{args.base}...{args.head}").splitlines()
    if files != [MANIFEST]:
        return 2
    before, after = (yaml.safe_load(run("git", "show", f"{rev}:{MANIFEST}"))
                     for rev in (args.base, args.head))
    kube_version = re.search(r"^KUBERNETES_VERSION=(v[0-9]+\.[0-9]+\.[0-9]+)$",
                             run("git", "show", f"{args.base}:{VERSIONS}"), flags=re.M)
    if not kube_version:
        parser.error("Expected a pinned Kubernetes version on the target branch")
    try:
        version = validate_upgrade(before, after)
        if render(before, kube_version[1]) != render(after, kube_version[1]):
            raise ValueError("Rendered configuration changes beyond version metadata")
    except ValueError as exc:
        print(f"Held: {exc}")
        return 2
    print(version)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
