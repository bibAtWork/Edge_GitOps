import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import Mock, patch

import yaml

from scripts.ci import kube_schemas as schemas


SCHEMA = {"type": "object", "description": "prose", "properties": {
    "description": {"type": "string", "description": "more prose"}}}
BASE = schemas.KUBERNETES.format(1, 37)


def crd(group, kind, field, served=True):
    return {"apiVersion": "apiextensions.k8s.io/v1", "kind": "CustomResourceDefinition",
            "metadata": {"name": f"{kind.lower()}s.{group}"},
            "spec": {"group": group, "names": {"kind": kind}, "versions": [
                {"name": "v1", "served": served, "schema": {"openAPIV3Schema": {
                    "type": "object", "properties": {"spec": {
                        "type": "object", "properties": {field: {"type": "string"}}}}}}}]}}


def repository(name, url, namespace="flux-system"):
    return {"kind": "HelmRepository", "metadata": {"name": name, "namespace": namespace}, "spec": {"url": url}}


def release(name, chart, repository_name, version="1.2.3", values=None, **spec):
    return {"kind": "HelmRelease", "metadata": {"name": name, "namespace": "flux-system"}, "spec": {
        "chart": {"spec": {"chart": chart, "version": version,
                           "sourceRef": {"kind": "HelmRepository", "name": repository_name}}},
        "values": values or {}, **spec}}


def fields(schema):
    return list(schema["properties"]["spec"]["properties"])


def throttled(url):
    raise urllib.error.HTTPError(url, 429, "Too Many Requests", {}, None)


class KubeSchemasTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def test_files_are_where_kubeconform_looks(self):
        self.assertEqual(schemas.schema_file("apps/v1", "Deployment"), Path("apps/deployment_v1.json"))
        self.assertEqual(schemas.schema_file("v1", "ConfigMap"), Path("v1/configmap_v1.json"))

    def test_sources_follow_each_catalogs_naming(self):
        core, = schemas.sources("v1", "ConfigMap", BASE)
        self.assertTrue(core.endswith("/v1.37.0-standalone-strict/configmap-v1.json"))
        builtin, catalog = schemas.sources("rbac.authorization.k8s.io/v1", "Role", BASE)
        self.assertTrue(builtin.endswith("/role-rbac-v1.json"))
        self.assertTrue(catalog.endswith("/rbac.authorization.k8s.io/role_v1.json"))

    def test_the_catalog_is_asked_when_the_first_source_lacks_the_type(self):
        def fetch(url):
            return SCHEMA if url.startswith(schemas.CATALOG) else None

        unpublished, origin = schemas.sync({("cilium.io/v2", "CiliumNetworkPolicy")}, self.root, BASE, fetch)
        self.assertEqual(unpublished, set())
        self.assertEqual(origin, {"cilium.io/v2/CiliumNetworkPolicy": "catalog"})
        written = json.loads((self.root / "cilium.io/ciliumnetworkpolicy_v2.json").read_text(encoding="utf-8"))
        self.assertEqual(written, {"type": "object", "properties": {"description": {"type": "string"}}})

    def test_a_type_nobody_publishes_is_named(self):
        unpublished, _ = schemas.sync({("example.test/v1", "Widget")}, self.root, BASE, lambda url: None)
        self.assertEqual(unpublished, {"example.test/v1/Widget"})

    def test_a_throttled_download_is_not_recorded_as_unpublished(self):
        with self.assertRaises(urllib.error.HTTPError):
            schemas.sync({("apps/v1", "Deployment")}, self.root, BASE, throttled)

    def test_only_not_found_means_the_catalog_lacks_it(self):
        def missing(url, timeout):
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)

        with patch("urllib.request.urlopen", missing):
            self.assertIsNone(schemas.fetch("https://example.test/a.json"))
        with patch("urllib.request.urlopen", lambda url, timeout: throttled(url)):
            with self.assertRaises(urllib.error.HTTPError):
                schemas.fetch("https://example.test/a.json")

    def test_a_present_schema_is_left_alone_unless_refreshed(self):
        target = self.root / "apps/deployment_v1.json"
        target.parent.mkdir()
        target.write_text("{}", encoding="utf-8")
        types = {("apps/v1", "Deployment")}
        schemas.sync(types, self.root, BASE, throttled)
        schemas.sync(types, self.root, BASE, lambda url: SCHEMA, refresh=True)
        self.assertIn("properties", target.read_text(encoding="utf-8"))
        self.assertEqual(schemas.sync(types, self.root, BASE, lambda url: None, refresh=True)[0], set())
        self.assertTrue(target.exists())

    def test_argo_types_are_left_to_the_generator(self):
        self.assertEqual(
            schemas.sync({("argoproj.io/v1alpha1", "Workflow")}, self.root, BASE, throttled), (set(), {}))

    def test_an_empty_render_is_an_error_not_an_empty_list(self):
        with self.assertRaises(ValueError):
            schemas.sync(set(), self.root, BASE, throttled)

    def test_sops_documents_are_not_counted(self):
        manifests = "apiVersion: v1\nkind: ConfigMap\n---\napiVersion: v1\nkind: Secret\nsops: {mac: x}\n---\n"
        self.assertEqual(schemas.resource_types(manifests), {("v1", "ConfigMap")})

    def test_comments_are_not_skipped_types(self):
        self.assertEqual(schemas.listed("# header\n\nv1/Widget\n"), ["v1/Widget"])

    def test_the_kubernetes_directory_follows_the_pinned_minor(self):
        base = schemas.kubernetes_base("TALOS_VERSION=v1.14.9\nKUBERNETES_VERSION=v1.37.4\n")
        self.assertTrue(base.endswith("/v1.37.0-standalone-strict"))
        for text in ("TALOS_VERSION=v1.14.9\n", "# KUBERNETES_VERSION=v1.37.4\n", "KUBERNETES_VERSION=latest\n"):
            with self.assertRaises(ValueError):
                schemas.kubernetes_base(text)

    def test_a_pinned_crd_wins_over_every_catalog(self):
        types = {("cilium.io/v1", "Thing")}
        pinned = schemas.crd_schemas([crd("cilium.io", "Thing", "pinnedField")])
        _, origin = schemas.sync(types, self.root, BASE, throttled, refresh=True, pinned=pinned)
        self.assertEqual(origin, {"cilium.io/v1/Thing": "pinned"})
        written = json.loads((self.root / "cilium.io/thing_v1.json").read_text(encoding="utf-8"))
        self.assertEqual(fields(written), ["pinnedField"])

    def test_a_crd_schema_refuses_unknown_fields_but_not_the_envelope(self):
        schema = schemas.crd_schemas([crd("example.test", "Widget", "size")])[("example.test/v1", "Widget")]
        self.assertFalse(schema["additionalProperties"])
        self.assertFalse(schema["properties"]["spec"]["additionalProperties"])
        self.assertLessEqual({"apiVersion", "kind", "metadata"}, set(schema["properties"]))

    def test_unserved_versions_and_other_documents_give_no_schema(self):
        self.assertEqual(schemas.crd_schemas(
            [crd("example.test", "Widget", "size", served=False), {"kind": "Deployment"}]), {})

    def test_a_served_version_without_a_schema_is_an_error(self):
        document = crd("example.test", "Widget", "size")
        del document["spec"]["versions"][0]["schema"]
        with self.assertRaises(ValueError):
            schemas.crd_schemas([document])

    def test_a_bare_equals_sign_in_a_crd_enum_loads(self):
        self.assertEqual(schemas.documents("enum:\n- =\n- '!='\n"), [{"enum": ["=", "!="]}])

    def test_releases_are_joined_to_their_repositories(self):
        found = schemas.releases([
            repository("jetstack", "https://charts.invalid"), repository("jetstack", "oci://other", "elsewhere"),
            release("cert-manager", "cert-manager", "jetstack", targetNamespace="certs")])
        self.assertEqual(found, [{"name": "cert-manager", "namespace": "certs", "chart": "cert-manager",
                                  "version": "1.2.3", "url": "https://charts.invalid", "values": {}}])

    def test_a_release_that_cannot_be_read_is_an_error_not_a_catalog_lookup(self):
        oci = {"kind": "HelmRelease", "metadata": {"name": "a", "namespace": "flux-system"},
               "spec": {"chartRef": {"kind": "OCIRepository", "name": "a"}}}
        readable = [repository("r", "https://charts.invalid"), release("b", "b", "r")]
        for documents in (readable + [release("a", "a", "missing")], readable + [oci], []):
            with self.assertRaises(ValueError):
                schemas.releases(documents)

    def test_crds_switched_off_in_the_cluster_are_still_read(self):
        found, = schemas.releases([repository("envoy", "oci://registry.invalid/charts"), release(
            "envoy-gateway", "gateway-helm", "envoy", values={"crds": {"enabled": False, "other": 1}, "x": 2})])
        self.assertEqual(found["values"], {"crds": {"enabled": True, "other": 1}, "x": 2})

    def test_a_chart_is_rendered_at_its_pin_with_its_crds(self):
        commands = []

        def run(command, **options):
            commands.append(command)
            return Mock(returncode=0, stdout="rendered", stderr="")

        classic = {"name": "a", "namespace": "n", "chart": "c", "version": "1.2.3",
                   "url": "https://charts.invalid", "values": {}}
        self.assertEqual(schemas.template(classic, "v1.37.4", run=run), "rendered")
        schemas.template({**classic, "url": "oci://registry.invalid/charts/"}, "v1.37.4", run=run)
        for command in commands:
            self.assertIn("--include-crds", command)
            self.assertEqual(command[command.index("--version") + 1], "1.2.3")
            self.assertEqual(command[command.index("--kube-version") + 1], "v1.37.4")
        self.assertIn("--repo", commands[0])
        self.assertNotIn("--repo", commands[1])
        self.assertIn("oci://registry.invalid/charts/c", commands[1])

    def test_a_chart_that_does_not_render_stops_the_refresh(self):
        failed = lambda command, **options: Mock(returncode=1, stdout="", stderr="no such version")
        with self.assertRaisesRegex(ValueError, "no such version"):
            schemas.template({"name": "a", "namespace": "n", "chart": "c", "version": "9", "url": "https://x",
                              "values": {}}, "v1.37.4", run=failed)

    def test_applied_crds_win_over_a_charts_copy_and_cilium_comes_from_its_tag(self):
        applied = [repository("r", "https://charts.invalid"), release("cilium", "cilium", "r", version="1.20.6"),
                   release("gateway", "gateway", "r"), crd("gateway.test", "Route", "applied")]
        urls = []

        def template(item, kube_version):
            return yaml.safe_dump(crd("gateway.test", "Route", "fromChart")) if item["name"] == "gateway" else ""

        def text(url):
            urls.append(url)
            return yaml.safe_dump(crd("cilium.io", "CiliumNetworkPolicy", "endpointSelector"))

        pinned = schemas.pinned_schemas(
            {("cilium.io/v1", "CiliumNetworkPolicy"), ("gateway.test/v1", "Route")},
            applied, "v1.37.4", template, text)
        self.assertEqual(fields(pinned[("gateway.test/v1", "Route")]), ["applied"])
        self.assertEqual(fields(pinned[("cilium.io/v1", "CiliumNetworkPolicy")]), ["endpointSelector"])
        self.assertEqual(urls, [schemas.CILIUM.format("1.20.6", "v1", "ciliumnetworkpolicies")])

    def test_cilium_crd_files_are_named_in_the_plural(self):
        self.assertEqual(schemas.plural("CiliumNetworkPolicy"), "ciliumnetworkpolicies")
        self.assertEqual(schemas.plural("CiliumLoadBalancerIPPool"), "ciliumloadbalancerippools")

    def test_the_report_names_what_no_pin_covers(self):
        text = schemas.report({"a/v1/A": "pinned", "apps/v1/Deployment": "kubernetes", "b/v1/B": "catalog"})
        self.assertIn("1 from pinned CRDs, 1 from the pinned Kubernetes minor, 1 from the unpinned", text)
        self.assertIn("Unpinned: b/v1/B", text)
        self.assertNotIn("Unpinned: a/v1/A", text)


if __name__ == "__main__":
    unittest.main()
