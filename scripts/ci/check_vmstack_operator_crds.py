"""Check that vmstack renders the CRDs required by its configured operator."""

import tempfile
from pathlib import Path

import yaml

from scripts.ci.common import ROOT, read_versions_env
from scripts.ci.renovate_workload_review import render_chart, version


MANIFEST = ROOT / "cluster/base/infrastructure/02-victoriametrics-stack/helmrelease.yaml"
REPOSITORIES = ROOT / "cluster/base/infrastructure/sources/helm-repositories.yaml"
VMESTIMATOR = ("CustomResourceDefinition", "vmestimators.operator.victoriametrics.com")


def check_rendered_crds(deployment_name, objects):
    deployment = objects.get(("Deployment", deployment_name), {})
    containers = deployment.get("spec", {}).get("template", {}).get("spec", {}).get("containers", [])
    operator = next((container for container in containers if container["name"] == "operator"), None)
    if operator is None:
        raise ValueError(f"Rendered vmstack is missing the operator container in {deployment_name}")

    image = operator["image"]
    _, _, tag = image.split("@", 1)[0].rpartition(":")
    if version(tag.removeprefix("v")) >= (0, 76, 0) and VMESTIMATOR not in objects:
        raise ValueError(f"{image} requires {VMESTIMATOR[1]}, which the Helm release does not install")


def main():
    release = yaml.safe_load(MANIFEST.read_text(encoding="utf-8"))
    source = release["spec"]["chart"]["spec"]["sourceRef"]
    repository = next(
        item["spec"]["url"] for item in yaml.safe_load_all(REPOSITORIES.read_text(encoding="utf-8"))
        if item and item["kind"] == source["kind"]
        and item["metadata"]["name"] == source["name"]
        and item["metadata"]["namespace"] == source["namespace"]
    )
    with tempfile.TemporaryDirectory(prefix="vmstack-chart-") as temporary:
        objects = render_chart(release, repository, read_versions_env()["KUBERNETES_VERSION"], Path(temporary))

    check_rendered_crds(f"{release['metadata']['name']}-victoria-metrics-operator", objects)
    print("The VictoriaMetrics Helm release provides the CRDs required by its operator.")


if __name__ == "__main__":
    main()
