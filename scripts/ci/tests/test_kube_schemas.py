import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

from scripts.ci import kube_schemas as schemas


SCHEMA = {"type": "object", "description": "prose", "properties": {
    "description": {"type": "string", "description": "more prose"}}}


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
        core, = schemas.sources("v1", "ConfigMap")
        self.assertTrue(core.endswith("/configmap-v1.json"))
        builtin, catalog = schemas.sources("rbac.authorization.k8s.io/v1", "Role")
        self.assertTrue(builtin.endswith("/role-rbac-v1.json"))
        self.assertTrue(catalog.endswith("/rbac.authorization.k8s.io/role_v1.json"))

    def test_the_catalog_is_asked_when_the_first_source_lacks_the_type(self):
        def fetch(url):
            return SCHEMA if url.startswith(schemas.CATALOG) else None

        unpublished = schemas.sync({("cilium.io/v2", "CiliumNetworkPolicy")}, self.root, fetch)
        self.assertEqual(unpublished, set())
        written = json.loads((self.root / "cilium.io/ciliumnetworkpolicy_v2.json").read_text(encoding="utf-8"))
        self.assertEqual(written, {"type": "object", "properties": {"description": {"type": "string"}}})

    def test_a_type_nobody_publishes_is_named(self):
        unpublished = schemas.sync({("example.test/v1", "Widget")}, self.root, lambda url: None)
        self.assertEqual(unpublished, {"example.test/v1/Widget"})

    def test_a_throttled_download_is_not_recorded_as_unpublished(self):
        with self.assertRaises(urllib.error.HTTPError):
            schemas.sync({("apps/v1", "Deployment")}, self.root, throttled)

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
        schemas.sync(types, self.root, throttled)
        schemas.sync(types, self.root, lambda url: SCHEMA, refresh=True)
        self.assertIn("properties", target.read_text(encoding="utf-8"))
        self.assertEqual(schemas.sync(types, self.root, lambda url: None, refresh=True), set())
        self.assertTrue(target.exists())

    def test_argo_types_are_left_to_the_generator(self):
        self.assertEqual(schemas.sync({("argoproj.io/v1alpha1", "Workflow")}, self.root, throttled), set())

    def test_an_empty_render_is_an_error_not_an_empty_list(self):
        with self.assertRaises(ValueError):
            schemas.sync(set(), self.root, throttled)

    def test_sops_documents_are_not_counted(self):
        manifests = "apiVersion: v1\nkind: ConfigMap\n---\napiVersion: v1\nkind: Secret\nsops: {mac: x}\n---\n"
        self.assertEqual(schemas.resource_types(manifests), {("v1", "ConfigMap")})

    def test_comments_are_not_skipped_types(self):
        self.assertEqual(schemas.listed("# header\n\nv1/Widget\n"), ["v1/Widget"])


if __name__ == "__main__":
    unittest.main()
