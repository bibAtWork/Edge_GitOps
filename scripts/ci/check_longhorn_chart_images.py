#!/usr/bin/env python3
"""Keep the pinned Longhorn images inside the cohort the chart release was built for.

The four longhorn-* images are one release with the chart, so they must equal its defaults.
The six CSI sidecars are republished by longhornio as dated rebuilds (v4.13.1-20261210) to
pick up base-image fixes between Longhorn releases. They are maintained separately (ADR-009):
a pin may be ahead of the chart's default by a newer rebuild or a patch release, never behind
it and never on another minor or major, which longhornio has not matched to this Longhorn.
"""
import argparse
import os
from pathlib import Path
import re
import subprocess
import tempfile

import yaml

from helm_artifacts import fetch_chart


ROOT = Path(__file__).resolve().parents[2]
MANIFEST = ROOT / "cluster/base/infrastructure/32-longhorn/helmrelease.yaml"
RELEASE_IMAGES = ("manager", "engine", "instanceManager", "shareManager")
SIDECAR_IMAGES = ("attacher", "provisioner", "resizer", "snapshotter",
                  "nodeDriverRegistrar", "livenessProbe")
# The same expression renovate.json gives the sidecars as their versioning.
SIDECAR_TAG = re.compile(r"^v(?P<major>\d+)\.(?P<minor>\d+)\.(?P<patch>\d+)(?:-(?P<build>\d+))?$")


def _sidecar(tag):
    match = SIDECAR_TAG.match(tag or "")
    if not match:
        return None
    return (int(match["major"]), int(match["minor"])), (int(match["patch"]), int(match["build"] or 0))


def mismatches(pinned, chart_defaults):
    errors = []
    for component in RELEASE_IMAGES:
        actual = pinned.get("longhorn", {}).get(component, {})
        expected = chart_defaults["longhorn"][component]
        for field in ("repository", "tag"):
            if actual.get(field) != expected[field]:
                errors.append(f"image.longhorn.{component}.{field}: "
                              f"pinned {actual.get(field)!r}, chart {expected[field]!r}")
    for component in SIDECAR_IMAGES:
        actual = pinned.get("csi", {}).get(component, {})
        expected = chart_defaults["csi"][component]
        name = f"image.csi.{component}.tag"
        if actual.get("repository") != expected["repository"]:
            errors.append(f"image.csi.{component}.repository: "
                          f"pinned {actual.get('repository')!r}, chart {expected['repository']!r}")
        pin, chart = _sidecar(actual.get("tag")), _sidecar(expected["tag"])
        if pin is None or chart is None:
            errors.append(f"{name}: cannot order pinned {actual.get('tag')!r} against chart {expected['tag']!r}")
        elif pin[0] != chart[0]:
            errors.append(f"{name}: pinned {actual['tag']!r} is another minor or major than chart {expected['tag']!r}")
        elif pin[1] < chart[1]:
            errors.append(f"{name}: pinned {actual['tag']!r} is older than chart {expected['tag']!r}")
    return errors


def check(helm="helm"):
    docs = list(yaml.safe_load_all(MANIFEST.read_text(encoding="utf-8")))
    repository = next(d["spec"]["url"] for d in docs if d.get("kind") == "HelmRepository")
    release = next(d for d in docs if d.get("kind") == "HelmRelease")
    chart = release["spec"]["chart"]["spec"]
    values = release["spec"]["values"]

    with tempfile.TemporaryDirectory(prefix="longhorn-chart-") as directory:
        chart_path = Path(directory) / "chart.tgz"
        version = chart["version"]
        fetch_chart(repository, chart["chart"], version, chart_path)
        env = os.environ.copy()
        for key, child in (("HELM_CACHE_HOME", "cache"),
                           ("HELM_CONFIG_HOME", "config"),
                           ("HELM_DATA_HOME", "data")):
            env[key] = str(Path(directory) / child)

        def run(*args):
            result = subprocess.run([helm, *args], capture_output=True,
                                    text=True, env=env)
            if result.returncode:
                raise RuntimeError(result.stderr)
            return result.stdout

        defaults = yaml.safe_load(run("show", "values", str(chart_path)))
        errors = mismatches(values["image"], defaults["image"])
        assert not errors, "Longhorn chart/image cohort mismatch:\n" + "\n".join(errors)

        values_path = Path(directory) / "values.yaml"
        values_path.write_text(yaml.safe_dump(values), encoding="utf-8")
        rendered = run("template", "longhorn", str(chart_path),
                       "--namespace", "longhorn-system", "--values", str(values_path))

    global_manager = next(d for d in yaml.safe_load_all(rendered)
                          if d and d.get("kind") == "Deployment"
                          and d["metadata"]["name"] == "longhorn-global-manager")
    container = global_manager["spec"]["template"]["spec"]["containers"][0]
    manager = values["image"]["longhorn"]["manager"]
    assert container["image"].endswith(
        f"/{manager['repository']}:{manager['tag']}"), "Global manager image ignores the pin"
    assert "global" in container["command"], "Global manager command changed; review the cohort"
    print(f"Longhorn {version} renders global-manager with its matching manager and CSI image cohort")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--helm", default="helm")
    check(parser.parse_args().helm)
