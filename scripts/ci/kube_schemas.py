#!/usr/bin/env python3
"""Keep the JSON schemas kubeconform validates against in the repository.

CI validates against the files under schemas/ and downloads none at run time: the public
catalogs are served by raw.githubusercontent.com, which throttles shared runners, and a
throttled download failed pull requests that had nothing wrong with them.

  sync            fetch the schema of every rendered resource type that has none yet
  sync --refresh  rebuild all of them for the pinned versions (needs helm)
  skip            print the types no catalog publishes, for kubeconform -skip

Built-in types come from the Kubernetes minor in versions.env. A refresh takes custom
types from the CRDs this repository pins: what the overlays apply themselves, then what
the pinned charts ship, then Cilium's sources at the chart's tag. Only types none of
those carry come from the unpinned catalog.
"""
import argparse
import copy
import importlib.util
import json
import re
import subprocess
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[2]
SCHEMAS = ROOT / "schemas"
UNPUBLISHED = SCHEMAS / "unpublished.txt"
OVERLAYS = ("1-node", "3-node", "1-node-config", "3-node-config")
# Applied by Flux's own Kustomization, so no overlay renders it.
FLUX_SYSTEM = "1-node/flux-system"
VERSIONS = ROOT / "cluster/base/infrastructure/15-system-upgrade-controller/config/versions.env"
# Generated in CI from the pinned Argo Workflows release, see kubeconform.yml.
GENERATED_GROUPS = {"argoproj.io"}
KUBERNETES = "https://raw.githubusercontent.com/yannh/kubernetes-json-schema/master/v{}.{}.0-standalone-strict"
CATALOG = "https://raw.githubusercontent.com/datreeio/CRDs-catalog/main"
# Cilium's operator registers its CRDs at run time, so no chart carries them.
CILIUM = "https://raw.githubusercontent.com/cilium/cilium/v{}/pkg/k8s/apis/cilium.io/client/crds/{}/{}.yaml"
# Switched off in the release, applied by 28-envoy-gateway/operator/crds.yaml from the same tag.
CRD_VALUES = {"envoy-gateway": {"crds": {"enabled": True}}}

_spec = importlib.util.spec_from_file_location("crd_generator", ROOT / "scripts" / "generate-crd-schemas.py")
_generator = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_generator)


class Loader(yaml.SafeLoader):
    """CRD enums list a bare `=`, which YAML 1.1 reads as a type of its own."""


Loader.add_constructor("tag:yaml.org,2002:value", Loader.construct_yaml_str)


def documents(manifests):
    return [item for item in yaml.load_all(manifests, Loader=Loader) if isinstance(item, dict)]


def resource_types(manifests):
    """(apiVersion, kind) of every document kubeconform is given; SOPS documents are filtered out first."""
    return {
        (document["apiVersion"], document["kind"])
        for document in documents(manifests)
        if "sops" not in document and document.get("apiVersion") and document.get("kind")
    }


def split(api_version):
    group, _, version = api_version.rpartition("/")
    return group, version


def schema_file(api_version, kind):
    """Where kubeconform looks: {{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json."""
    # For the core group kubeconform's {{.Group}} is the version itself ("v1").
    return Path(api_version.split("/")[0]) / f"{kind.lower()}_{split(api_version)[1]}.json"


def kubernetes_base(versions_env):
    """The schema directory of the pinned Kubernetes minor; patch releases change no API."""
    found = re.search(r"^KUBERNETES_VERSION=v(\d+)\.(\d+)\.\d+\s*$", versions_env, re.MULTILINE)
    if not found:
        raise ValueError("versions.env pins no KUBERNETES_VERSION of the form v1.2.3")
    return KUBERNETES.format(*found.groups())


def sources(api_version, kind, base):
    group, version = split(api_version)
    suffix = f"-{group.split('.')[0]}-{version}" if group else f"-{version}"
    urls = [f"{base}/{kind.lower()}{suffix}.json"]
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


def crd_schemas(manifests):
    """(apiVersion, kind) -> strict schema for every served version of every CRD among the documents."""
    found = {}
    for document in manifests:
        if document.get("kind") != "CustomResourceDefinition":
            continue
        spec = document["spec"]
        for version in spec["versions"]:
            if not version.get("served", True):
                continue
            schema = (version.get("schema") or {}).get("openAPIV3Schema")
            if not schema:
                raise ValueError(f"CRD {document['metadata']['name']} serves a version without a schema")
            root = _generator.strict_schema(copy.deepcopy(schema))
            # Kubernetes accepts these whether or not the CRD spells them out.
            properties = root.setdefault("properties", {})
            properties.setdefault("apiVersion", {"type": "string"})
            properties.setdefault("kind", {"type": "string"})
            properties.setdefault("metadata", {"type": "object"})
            found[(f"{spec['group']}/{version['name']}", spec["names"]["kind"])] = root
    return found


def releases(manifests):
    """Every HelmRelease joined to its HelmRepository. One that cannot be read is an error:
    its types would silently fall back to the unpinned catalog."""
    repositories = {
        (item["metadata"].get("namespace"), item["metadata"]["name"]): item["spec"]
        for item in manifests if item.get("kind") == "HelmRepository"
    }
    found = {}
    for item in manifests:
        if item.get("kind") != "HelmRelease":
            continue
        name = item["metadata"]["name"]
        namespace = item["metadata"].get("namespace")
        spec = item["spec"]
        chart = (spec.get("chart") or {}).get("spec") or {}
        source = chart.get("sourceRef") or {}
        repository = repositories.get((source.get("namespace", namespace), source.get("name")))
        if not chart.get("chart") or not chart.get("version") or repository is None:
            raise ValueError(f"HelmRelease {name}: chart, version or repository cannot be read")
        found.setdefault((namespace, name), {
            "name": name,
            "namespace": spec.get("targetNamespace") or namespace,
            "chart": chart["chart"],
            "version": str(chart["version"]),
            "url": repository["url"],
            "values": merged(spec.get("values") or {}, CRD_VALUES.get(name, {})),
        })
    if not found:
        raise ValueError("the overlays rendered no HelmRelease")
    return list(found.values())


def merged(values, override):
    result = dict(values)
    for key, value in override.items():
        result[key] = merged(result.get(key) or {}, value) if isinstance(value, dict) else value
    return result


def template(release, kube_version, helm="helm", run=subprocess.run):
    """Everything the pinned chart renders, its crds/ directory included."""
    with tempfile.TemporaryDirectory() as directory:
        values = Path(directory) / "values.yaml"
        values.write_text(yaml.safe_dump(release["values"]), encoding="utf-8")
        oci = release["url"].startswith("oci://")
        chart = f"{release['url'].rstrip('/')}/{release['chart']}" if oci else release["chart"]
        command = [helm, "template", release["name"], chart, "--version", release["version"],
                   "--namespace", release["namespace"], "--values", str(values),
                   "--include-crds", "--skip-tests", "--kube-version", kube_version]
        if not oci:
            command += ["--repo", release["url"]]
        process = run(command, capture_output=True, encoding="utf-8", timeout=420)
    if process.returncode != 0:
        raise ValueError(f"helm template {release['name']} failed: {process.stderr.strip()[-500:]}")
    return process.stdout


def plural(kind):
    return kind.lower()[:-1] + "ies" if kind.endswith("y") else kind.lower() + "s"


def fetch_text(url):
    with urllib.request.urlopen(url, timeout=60) as response:
        return response.read().decode("utf-8")


def pinned_schemas(types, applied, kube_version, template_fn=template, text_fn=fetch_text):
    """Schemas from the CRDs this repository pins. What it applies itself wins over a chart's copy."""
    pinned = {}
    charts = releases(applied)
    for release in charts:
        pinned.update(crd_schemas(documents(template_fn(release, kube_version))))
    cilium = [release["version"].removeprefix("v") for release in charts if release["chart"] == "cilium"]
    for api_version, kind in sorted(types):
        group, version = split(api_version)
        if group == "cilium.io" and cilium:
            url = CILIUM.format(cilium[0], version, plural(kind))
            pinned.update(crd_schemas(documents(text_fn(url))))
    pinned.update(crd_schemas(applied))
    return pinned


def sync(types, root, base, fetch_fn=fetch, refresh=False, pinned=None):
    """Write the schemas. Returns the types that no source publishes and each written type's source."""
    if not types:
        raise ValueError("the overlays rendered no resources")
    pinned = pinned or {}
    unpublished, origin = set(), {}
    for api_version, kind in sorted(types):
        if split(api_version)[0] in GENERATED_GROUPS:
            continue
        target = root / schema_file(api_version, kind)
        if target.exists() and not refresh:
            continue
        name = f"{api_version}/{kind}"
        schema = pinned.get((api_version, kind))
        if schema is not None:
            origin[name] = "pinned"
        else:
            for url in sources(api_version, kind, base):
                schema = fetch_fn(url)
                if schema is not None:
                    origin[name] = "catalog" if url.startswith(CATALOG) else "kubernetes"
                    break
        if schema is not None:
            target.parent.mkdir(parents=True, exist_ok=True)
            text = json.dumps(without_descriptions(schema), sort_keys=True, separators=(",", ":"))
            target.write_text(text + "\n", encoding="utf-8", newline="\n")
        elif not target.exists():
            unpublished.add(name)
    return unpublished, origin


def render(overlay):
    return subprocess.run(
        ["kubectl", "kustomize", "--load-restrictor", "LoadRestrictionsNone",
         str(ROOT / "cluster" / "overlays" / overlay)],
        check=True, capture_output=True, encoding="utf-8",
    ).stdout


def report(origin):
    """What each refreshed schema was built from, naming the ones no pin covers."""
    counts = {source: sum(1 for value in origin.values() if value == source)
              for source in ("pinned", "kubernetes", "catalog")}
    lines = [f"{counts['pinned']} from pinned CRDs, {counts['kubernetes']} from the pinned Kubernetes minor, "
             f"{counts['catalog']} from the unpinned catalog."]
    lines += [f"Unpinned: {name}" for name, source in sorted(origin.items()) if source == "catalog"]
    return "\n".join(lines)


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
    rendered = [render(overlay) for overlay in OVERLAYS]
    types = set().union(*(resource_types(manifests) for manifests in rendered))
    versions = VERSIONS.read_text(encoding="utf-8")
    base = kubernetes_base(versions)
    if fetch(f"{base}/deployment-apps-v1.json") is None:
        raise ValueError(f"no schemas are published at {base}")
    pinned = None
    if args.refresh:
        applied = [item for manifests in rendered + [render(FLUX_SYSTEM)] for item in documents(manifests)]
        kube_version = re.search(r"^KUBERNETES_VERSION=(\S+)", versions, re.MULTILINE).group(1)
        pinned = pinned_schemas(types, applied, kube_version)
    unpublished, origin = sync(types, SCHEMAS, base, refresh=args.refresh, pinned=pinned)
    header = "# Rendered resource types no schema catalog publishes: kubeconform skips exactly these.\n"
    UNPUBLISHED.write_text(header + "".join(f"{name}\n" for name in sorted(unpublished)),
                           encoding="utf-8", newline="\n")
    print(f"{len(types)} resource types, {len(unpublished)} without a published schema")
    if args.refresh:
        print(report(origin))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
