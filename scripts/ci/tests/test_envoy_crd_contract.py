import unittest
from pathlib import Path

import yaml

from scripts.ci.platform_contracts import check_envoy_crd_source


MANIFESTS = Path(__file__).resolve().parents[3] / "cluster/base/infrastructure/28-envoy-gateway/operator"


class EnvoyCrdSourceTest(unittest.TestCase):
    """The committed manifests, and each way the CRDs could drift from the controller."""

    def setUp(self):
        self.docs = [document for name in ("helmrelease.yaml", "crds.yaml")
                     for document in yaml.safe_load_all((MANIFESTS / name).read_text(encoding="utf-8")) if document]
        self.release, self.source, self.crds = (
            next(d for d in self.docs if d["kind"] == kind)
            for kind in ("HelmRelease", "GitRepository", "Kustomization"))

    def assert_refused(self):
        with self.assertRaises(AssertionError):
            check_envoy_crd_source(self.docs)

    def test_the_committed_pins_agree(self):
        check_envoy_crd_source(self.docs)

    def test_a_chart_that_moved_alone_is_refused(self):
        self.release["spec"]["chart"]["spec"]["version"] = "99.0.0"
        self.assert_refused()

    def test_a_tag_that_moved_alone_is_refused(self):
        self.source["spec"]["ref"] = {"tag": "v99.0.0"}
        self.assert_refused()

    def test_a_moving_ref_beside_the_tag_is_refused(self):
        self.source["spec"]["ref"]["branch"] = "main"
        self.assert_refused()

    def test_another_source_is_refused(self):
        self.crds["spec"]["sourceRef"] = {"kind": "GitRepository", "name": "flux-system"}
        self.assert_refused()

    def test_a_path_outside_the_checkout_is_refused(self):
        self.crds["spec"]["path"] = "./charts/gateway-helm/charts/crds/crds"
        self.assert_refused()

    def test_pruning_crds_is_refused(self):
        self.crds["spec"]["prune"] = True
        self.assert_refused()


if __name__ == "__main__":
    unittest.main()
