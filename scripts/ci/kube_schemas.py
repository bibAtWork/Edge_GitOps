#!/usr/bin/env python3
"""Keep the JSON schemas kubeconform validates against in the repository.

CI validates against the files under schemas/ and downloads none at run time: the public
catalogs are served by raw.githubusercontent.com, which throttles shared runners, and a
throttled download failed pull requests that had nothing wrong with them.

  sync            fetch the schema of every rendered resource type that has none yet
  sync --refresh  fetch all of them again, after an upgrade added fields
  skip            print the types no catalog publishes, for kubeconform -skip
"""
import argparse
import json
import subprocess
import urllib.error
import urllib.request
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[2]
SCHEMAS = ROOT / "schemas"
UNPUBLISHED = SCHEMAS / "unpublished.txt"
OVERLAYS = ("1-node", "3-node", "1-node-config", "3-node-config")
# Generated in CI from the pinned Argo Workflows release, see kubeconform.yml.
GENERATED_GROUPS = {"argoproj.io"}
KUBERNETES = "https://raw.githubusercontent.com/yannh/kubernetes-json-schema/master/master-standalone-strict"
CATALOG = "https://raw.githubusercontent.com/datreeio/CRDs-catalog/main"


def resource_types(manifests):
    """(apiVersion, kind) of every document kubeconform is given; SOPS documents are filtered out first."""
    return {
        (document["apiVersion"], document["kind"])
        for document in yaml.safe_load_all(manifests)
        if isinstance(document, dict) and "sops" not in document
        and document.get("apiVersion") and document.get("kind")
    }


def split(api_version):
    group, _, version = api_version.rpartition("/")
    return group, version


def schema_file(api_version, kind):
    """Where kubeconform looks: {{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json."""
    # For the core group kubeconform's {{.Group}} is the version itself ("v1").
    return Path(api_version.split("/")[0]) / f"{kind.lower()}_{split(api_version)[1]}.json"


def sources(api_version, kind):
    group, version = split(api_version)
    suffix = f"-{group.split('.')[0]}-{version}" if group else f"-{version}"
    urls = [f"{KUBERNETES}/{kind.lower()}{suffix}.json"]
    if group:
        urls.append(f"{CATALOG}/{group}/{kind.lower()}_{version}.json")
    return urls


def without_descriptions(node):
    """Drop the prose, most of a schema's size. A property that is itself named description stays."""
    if isinstance(node, dict):
        return {key: without_descriptions(value) for key, value in node.items()
                if not (key == "description" and isinstance(value, str))}
    if isinstance(node, list):
        return [without_descriptions(item) for item in node]
    return node


def fetch(url):
    """The schema, or None when the catalog does not have it. Anything else is an error."""
    try:
        with urllib.request.urlopen(url, timeout=60) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return None
        raise


def sync(types, root, fetch_fn=fetch, refresh=False):
    """Write the missing schemas and return the types that no source publishes."""
    if not types:
        raise ValueError("the overlays rendered no resources")
    unpublished = set()
    for api_version, kind in sorted(types):
        if split(api_version)[0] in GENERATED_GROUPS:
            continue
        target = root / schema_file(api_version, kind)
        if target.exists() and not refresh:
            continue
        found = (fetch_fn(url) for url in sources(api_version, kind))
        schema = next((item for item in found if item is not None), None)
        if schema is not None:
            target.parent.mkdir(parents=True, exist_ok=True)
            text = json.dumps(without_descriptions(schema), sort_keys=True, separators=(",", ":"))
            target.write_text(text + "\n", encoding="utf-8", newline="\n")
        elif not target.exists():
            unpublished.add(f"{api_version}/{kind}")
    return unpublished


def render(overlay):
    return subprocess.run(
        ["kubectl", "kustomize", "--load-restrictor", "LoadRestrictionsNone",
         str(ROOT / "cluster" / "overlays" / overlay)],
        check=True, capture_output=True, encoding="utf-8",
    ).stdout


def listed(text):
    return [line.strip() for line in text.splitlines() if line.strip() and not line.startswith("#")]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=("sync", "skip"))
    parser.add_argument("--refresh", action="store_true")
    args = parser.parse_args(argv)
    if args.command == "skip":
        print(",".join(listed(UNPUBLISHED.read_text(encoding="utf-8"))))
        return 0
    types = set().union(*(resource_types(render(overlay)) for overlay in OVERLAYS))
    unpublished = sync(types, SCHEMAS, refresh=args.refresh)
    header = "# Rendered resource types no schema catalog publishes: kubeconform skips exactly these.\n"
    UNPUBLISHED.write_text(header + "".join(f"{name}\n" for name in sorted(unpublished)),
                           encoding="utf-8", newline="\n")
    print(f"{len(types)} resource types, {len(unpublished)} without a published schema")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
