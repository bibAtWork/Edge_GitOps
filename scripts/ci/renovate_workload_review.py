#!/usr/bin/env python3
"""Verify exact Renovate workload updates without access to the live cluster."""

import argparse
import re
import subprocess
import tempfile
from copy import deepcopy
from pathlib import Path

import yaml

from scripts.ci.renovate_chart_review import run, without_version_labels
from scripts.ci.helm_artifacts import fetch_chart
from scripts.ci.renovate_workflows import workload_profile


INFRA = "cluster/base/infrastructure"
DAGSTER = "cluster/base/applications/lakehouse/dagster.yaml"
OTEL = f"{INFRA}/03-otel-collector"
CHARTS = {
    "external-dns": (f"{INFRA}/08-external-dns/helmrelease.yaml",
                     "https://kubernetes-sigs.github.io/external-dns/"),
    "node-exporter": (f"{INFRA}/35-node-exporter/helmrelease.yaml",
                      "https://prometheus-community.github.io/helm-charts"),
    "zot": (f"{INFRA}/12-zot/operator/helmrelease.yaml", "https://zotregistry.dev/helm-charts"),
}
IMAGES = {
    "dagster": (("Deployment", DAGSTER, ("prepare-home", "web", "daemon"), "docker.io/dagster/dagster-k8s"),),
    "otel": (
        ("DaemonSet", f"{OTEL}/daemonset.yaml", ("otel-agent",), "otel/opentelemetry-collector-contrib"),
        ("Deployment", f"{OTEL}/gateway-deployment.yaml", ("otel-gateway",), "otel/opentelemetry-collector-contrib"),
    ),
    "aws-cli": (("Job", f"{INFRA}/01-seaweedfs/bucket-init-job.yaml", ("create-buckets",), "amazon/aws-cli"),),
    "local-path": (("Deployment", f"{INFRA}/00-local-path-provisioner/local-path-provisioner.yaml",
                    ("local-path-provisioner",), "docker.io/rancher/local-path-provisioner"),),
    "keycloak": (("CronJob", f"{INFRA}/26-keycloak/config-cli-job.yaml",
                  ("config-cli",), "docker.io/adorsys/keycloak-config-cli"),),
}


def version(value):
    match = re.fullmatch(r"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)", value)
    if not match:
        raise ValueError(f"Expected a stable version, got {value!r}")
    return tuple(map(int, match.groups()))


def selected_image(profile, refs, repository):
    suffix = {
        "dagster": r"@sha256:[a-f0-9]{64}",
        "keycloak": r"-\d+\.\d+\.\d+",
    }.get(profile, "")
    # The provisioner tags releases `v0.0.39`; the prefix belongs to the reference, not the version.
    prefix = {"local-path": "v"}.get(profile, "")
    pattern = re.compile(re.escape(repository) + ":" + prefix + r"(\d+\.\d+\.\d+)(" + suffix + ")")
    old, new = (pattern.fullmatch(ref) for ref in refs)
    if not old or not new:
        raise ValueError("Unexpected image repository, version format or digest")
    before, after = version(old[1]), version(new[1])
    if before[0] != after[0] or after <= before:
        raise ValueError("Expected a forward same-major image update")
    if profile in {"dagster", "local-path"} and before[:2] != after[:2]:
        raise ValueError(f"{profile} smoke tests cover patch releases")
    if profile == "keycloak" and old[2] != new[2]:
        raise ValueError("Keycloak target version changed")
    return new[0]


def pod(kind, documents):
    resources = [doc for doc in documents if doc["kind"] == kind]
    if len(resources) != 1:
        raise ValueError(f"Expected one {kind}")
    spec = resources[0]["spec"]
    if kind == "CronJob":
        spec = spec["jobTemplate"]["spec"]
    return spec["template"]["spec"]


def images_for_update(profile, read, base, head):
    candidates = set()
    for kind, file, names, repository in IMAGES[profile]:
        previous, proposed = ([doc for doc in read(ref, file) if doc] for ref in (base, head))
        modified = deepcopy(previous)
        old, new = pod(kind, modified), pod(kind, proposed)
        old_refs, new_refs = ({c["name"]: c for c in spec.get("initContainers", []) + spec["containers"]}
                              for spec in (old, new))
        for name in names:
            candidate = selected_image(profile, (old_refs[name]["image"], new_refs[name]["image"]), repository)
            candidates.add(candidate)
            old_refs[name]["image"] = candidate
        if modified != proposed:
            raise ValueError(f"Unexpected extra changes in {file}")
    if len(candidates) != 1:
        raise ValueError("All workload containers must use the same candidate")
    return candidates.pop()


def chart_version(release):
    return release["spec"]["chart"]["spec"]["version"]


def chart_upgrade(profile, previous, proposed):
    before, after = map(version, (chart_version(previous), chart_version(proposed)))
    if after <= before or (profile != "node-exporter" and before[0] != after[0]):
        raise ValueError("Expected a supported forward chart update")
    modified = deepcopy(previous)
    modified["spec"]["chart"]["spec"]["version"] = chart_version(proposed)
    if modified != proposed:
        raise ValueError("The PR changes more than the chart version")
    return before[0] != after[0]


def render_chart(release, repository, kube_version, temp):
    values = temp / "values.yaml"
    values.write_text(yaml.safe_dump(release["spec"]["values"]), encoding="utf-8")
    name = release["metadata"]["name"]
    chart = release["spec"]["chart"]["spec"]["chart"]
    package = temp / "chart.tgz"
    fetch_chart(repository, chart, chart_version(release), package)
    raw = run("helm", "template", name, str(package), "--namespace",
              release["metadata"]["namespace"], "-f", str(values),
              "--include-crds", "--skip-tests", "--is-upgrade", "--kube-version", kube_version)
    result = {}
    for doc in filter(None, yaml.safe_load_all(raw)):
        key = (doc["kind"], doc["metadata"]["name"])
        if key in result:
            raise ValueError("Duplicate chart object")
        without_version_labels(doc["metadata"])
        template = doc.get("spec", {}).get("template", {})
        if "metadata" in template:
            without_version_labels(template["metadata"])
        result[key] = doc
    if not result:
        raise ValueError("Empty chart render")
    return result


def compare_charts(profile, previous, proposed):
    if previous.keys() != proposed.keys():
        raise ValueError("The set of rendered resources changed")
    crds = []
    for key, resource in proposed.items():
        if previous[key] == resource:
            continue
        if profile == "external-dns" and key in {
            ("CustomResourceDefinition", "dnsendpoints.externaldns.k8s.io"),
            ("CustomResourceDefinition", "dnsrecords.externaldns.k8s.io"),
        }:
            crds.append(resource)
        else:
            raise ValueError(f"Rendered {key[0]}/{key[1]} changed")
    return crds


def read_at(revision, file):
    return list(yaml.safe_load_all(run("git", "show", f"{revision}:{file}")))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True)
    parser.add_argument("--head", required=True)
    parser.add_argument("--kube-context", help="Isolated CI Kubernetes context for server dry-runs")
    parser.add_argument("--identify", action="store_true", help="Print the applicable profile without running it")
    args = parser.parse_args()
    if any(not re.fullmatch("[a-f0-9]{40}", ref) for ref in (args.base, args.head)):
        parser.error("Expected exact Git revisions")
    files = set(run("git", "diff", "--name-only", args.base, args.head).splitlines())
    profile = workload_profile(files)
    if profile is None:
        return 2
    if args.identify:
        print(profile)
        return 0
    try:
        with tempfile.TemporaryDirectory() as directory:
            temp = Path(directory)
            if profile in CHARTS:
                file, repository = CHARTS[profile]
                previous, proposed = (read_at(ref, file)[0] for ref in (args.base, args.head))
                major = chart_upgrade(profile, previous, proposed)
                versions = run("git", "show", f"{args.base}:{INFRA}/15-system-upgrade-controller/config/versions.env")
                kube = re.search(r"^KUBERNETES_VERSION=(v\d+\.\d+\.\d+)$", versions, re.M)[1]
                old, new = (render_chart(doc, repository, kube, temp) for doc in (previous, proposed))
                crds = compare_charts(profile, old, new)
                if crds:
                    if args.kube_context != "kind-renovate-review":
                        raise ValueError("ExternalDNS CRD changes require the isolated CI API server")
                    manifests = temp / "candidate-crds.yaml"
                    manifests.write_text(yaml.safe_dump_all(crds), encoding="utf-8")
                    run("kubectl", "--context", args.kube_context, "apply", "--server-side",
                        "--dry-run=server", "-f", str(manifests))
                subject = chart_version(proposed)
                if major:
                    print("Rendered equivalence verified. Major update still requires human approval.")
            else:
                from scripts.ci.renovate_smoke import verify

                subject = images_for_update(profile, read_at, args.base, args.head)
                verify(profile, subject, args.base, read_at, temp, head=args.head, context=args.kube_context)
    except subprocess.SubprocessError:
        print(f"Review held: {profile} test command failed or timed out")
        return 1
    except (ValueError, KeyError, TypeError, RuntimeError) as error:
        print(f"Review held: {error}")
        return 1
    print(f"Preflight passed: {profile} {subject} ({args.base} / {args.head})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
