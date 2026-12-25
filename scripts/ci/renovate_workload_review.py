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
from scripts.ci.helm_artifacts import chart_entry, fetch_chart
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


def forward_same_major(before, after):
    """True when one image reference moves to a newer release of the same image and major."""
    pattern = (r"(?P<repository>[^@]+?):v?(?P<version>\d+(?:\.\d+)*)"
               r"(?P<variant>-[A-Za-z][\w.-]*)?(?P<digest>@sha256:[a-f0-9]{64})?")
    old, new = (re.fullmatch(pattern, ref) for ref in (before, after))
    if before == after or not old or not new:
        return False
    if any(old[part] != new[part] for part in ("repository", "variant")) or bool(old["digest"]) != bool(new["digest"]):
        return False
    first, second = (tuple(map(int, match["version"].split("."))) for match in (old, new))
    return first[0] == second[0] and second >= first


def images_for_update(profile, read, base, head):
    """The candidate image to test, or None when the PR only moves another image in those files.

    A profile's test covers its own image. Another image beside it (an init container) may move
    forward within its major like any image without a profile: the image gate judges it, and the
    cluster's health after the merge.
    """
    references, others = [], False
    for kind, file, names, repository in IMAGES[profile]:
        previous, proposed = ([doc for doc in read(ref, file) if doc] for ref in (base, head))
        modified = deepcopy(previous)
        old, new = pod(kind, modified), pod(kind, proposed)
        old_refs, new_refs = ({c["name"]: c for c in spec.get("initContainers", []) + spec["containers"]}
                              for spec in (old, new))
        for name, container in old_refs.items():
            if (name not in names and name in new_refs
                    and forward_same_major(container["image"], new_refs[name]["image"])):
                container["image"] = new_refs[name]["image"]
                others = True
        for name in names:
            references.append(((old_refs[name]["image"], new_refs[name]["image"]), repository))
            old_refs[name]["image"] = new_refs[name]["image"]
        if modified != proposed:
            raise ValueError(f"Unexpected extra changes in {file}")
    if others and all(before == after for (before, after), _ in references):
        return None
    candidates = {selected_image(profile, refs, repository) for refs, repository in references}
    if len(candidates) != 1:
        raise ValueError("All workload containers must use the same candidate")
    return candidates.pop()


def nothing_to_test(profile, read, base, head):
    """True for a PR in a profile's files that leaves the profile's own image alone."""
    if profile not in IMAGES:
        return False
    try:
        return images_for_update(profile, read, base, head) is None
    except (ValueError, KeyError, TypeError):
        return False  # The preflight runs and says why.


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


def image_update(previous, proposed):
    """The (old, new) tag of a PR that changes nothing but the image tag in the chart's values."""
    before, after = (release["spec"]["values"]["image"]["tag"] for release in (previous, proposed))
    old, new = (re.fullmatch(r"(v?)(\d+\.\d+\.\d+)", str(tag)) for tag in (before, after))
    if not old or not new or old[1] != new[1]:
        raise ValueError("Expected a stable image tag in the same format")
    if version(new[2])[0] != version(old[2])[0] or version(new[2]) <= version(old[2]):
        raise ValueError("Expected a forward same-major image update")
    modified = deepcopy(previous)
    modified["spec"]["values"]["image"]["tag"] = after
    if modified != proposed:
        raise ValueError("The PR changes more than the image tag")
    return before, after


def within_chart_major(tag, app_version):
    """A chart is written for the major of its application version; an image must not pass it."""
    shipped = re.match(r"v?(\d+)\.", str(app_version or ""))
    if not shipped:
        raise ValueError(f"The chart names no application version to bound image {tag} by")
    if int(re.match(r"v?(\d+)", tag)[1]) > int(shipped[1]):
        raise ValueError(f"Image {tag} is a newer major than the chart's application version {app_version}")


def retagged(node, repository, before, after):
    """Rendered objects as they should look when only that image moved."""
    if isinstance(node, dict):
        return {key: retagged(value, repository, before, after) for key, value in node.items()}
    if isinstance(node, list):
        return [retagged(value, repository, before, after) for value in node]
    reference = f"{repository}:{before}"
    if isinstance(node, str) and (node == reference or node.endswith("/" + reference)):
        return node[:-len(before)] + after
    return node


def compare_image_renders(previous, proposed, repository, before, after):
    expected = retagged(previous, repository, before, after)
    if expected == previous:
        raise ValueError("The chart does not render the image the PR changes")
    if expected != proposed:
        different = sorted(f"{kind}/{name}" for kind, name in expected.keys() | proposed.keys()
                           if expected.get((kind, name)) != proposed.get((kind, name)))
        raise ValueError(f"The image update changes more than the image: {', '.join(different)}")


def review_image_update(previous, proposed, repository, kube_version, temp):
    before, after = image_update(previous, proposed)
    chart = previous["spec"]["chart"]["spec"]
    within_chart_major(after, chart_entry(repository, chart["chart"], chart["version"]).get("appVersion"))
    old, new = (render_chart(doc, repository, kube_version, temp) for doc in (previous, proposed))
    compare_image_renders(old, new, previous["spec"]["values"]["image"]["repository"], before, after)
    return f"image {before} -> {after}"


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
    if profile is None or nothing_to_test(profile, read_at, args.base, args.head):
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
                versions = run("git", "show", f"{args.base}:{INFRA}/15-system-upgrade-controller/config/versions.env")
                kube = re.search(r"^KUBERNETES_VERSION=(v\d+\.\d+\.\d+)$", versions, re.M)[1]
                if chart_version(previous) == chart_version(proposed):
                    subject = review_image_update(previous, proposed, repository, kube, temp)
                else:
                    major = chart_upgrade(profile, previous, proposed)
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
