"""The gate sees every image the manifests name, so none merges unscanned."""
import importlib.util
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from common import ROOT, parse_docs  # noqa: E402

SPEC = importlib.util.spec_from_file_location("pr_image_gate_references", ROOT / "scripts/pr-image-gate.py")
GATE = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = GATE
SPEC.loader.exec_module(GATE)

STOCK = "ghcr.io/cloudnative-pg/postgresql:"


def cluster(tag):
    return {"apiVersion": "postgresql.cnpg.io/v1", "kind": "Cluster", "metadata": {"name": "db"},
            "spec": {"imageName": STOCK + tag}}


class ImageReferences(unittest.TestCase):
    def test_every_database_in_the_tree_shows_its_image_to_the_gate(self):
        seen = {}
        for path in sorted((ROOT / "cluster").rglob("*.yaml")):
            text = path.read_text(encoding="utf-8")
            if "apiVersion: postgresql.cnpg.io/v1" not in text:
                continue
            for doc in parse_docs(text):
                if doc.get("kind") == "Cluster":
                    refs = GATE.static_images(doc)[0]
                    seen[doc["metadata"]["name"]] = doc["spec"]["imageName"] in refs.values()
        self.assertGreaterEqual(len(seen), 5)
        self.assertEqual([name for name, found in seen.items() if not found], [])

    def test_a_rendered_cluster_counts_as_an_image_too(self):
        images = set()
        GATE._collect_rendered(cluster("16.16"), images)
        self.assertEqual(images, {STOCK + "16.16"})

    def verdict(self, old, new, scores):
        result = {"pairs": [{"kind": "static", "file": "db.yaml", "path": "Cluster/db::spec.imageName",
                             "old": STOCK + old, "new": STOCK + new}]}
        with patch.object(GATE, "scan_image", side_effect=lambda image, _: scores.get(image)), \
                patch.object(GATE, "better_candidate", return_value=(True, "latest")):
            return GATE.evaluate(result, "trivy", "crane", ["minor-update"])

    def test_a_database_patch_with_no_worse_findings_merges(self):
        verdict = self.verdict("16.15", "16.16", {STOCK + "16.15": 9.8, STOCK + "16.16": 9.8})
        self.assertTrue(verdict["merge"])

    def test_a_database_patch_with_worse_findings_or_no_scan_is_held(self):
        for scores in ({STOCK + "16.15": 7.5, STOCK + "16.16": 9.8}, {STOCK + "16.15": 9.8}):
            with self.subTest(scores=scores):
                self.assertFalse(self.verdict("16.15", "16.16", scores)["merge"])


    def test_an_extension_image_is_seen_by_the_gate(self):
        reference = "ghcr.io/tensorchord/vchord-scratch:pg18-v1.1.1"
        doc = cluster("18.7")
        doc["spec"]["postgresql"] = {"extensions": [{"name": "vchord", "image": {"reference": reference}}]}
        self.assertIn(reference, GATE.static_images(doc)[0].values())
        rendered = set()
        GATE._collect_rendered(doc, rendered)
        self.assertIn(reference, rendered)

    def test_extension_updates_within_their_postgresql_major_are_ordered(self):
        for old, new, merges in (
                ("ghcr.io/tensorchord/vchord-scratch:pg18-v1.1.1", "ghcr.io/tensorchord/vchord-scratch:pg18-v1.2.0", True),
                ("ghcr.io/tensorchord/vchord-scratch:pg18-v1.1.1", "ghcr.io/tensorchord/vchord-scratch:pg19-v1.1.1", False),
                ("ghcr.io/cloudnative-pg/pgvector:0.8.6-18-trixie", "ghcr.io/cloudnative-pg/pgvector:0.8.7-18-trixie", True)):
            result = {"pairs": [{"kind": "static", "file": "db.yaml", "path": "x", "old": old, "new": new}]}
            with self.subTest(new=new), patch.object(GATE, "scan_image", return_value=0.0), \
                    patch.object(GATE, "better_candidate", return_value=(True, "latest")):
                self.assertEqual(GATE.evaluate(result, "trivy", "crane", ["minor-update"])["merge"], merges)


if __name__ == "__main__":
    unittest.main()
