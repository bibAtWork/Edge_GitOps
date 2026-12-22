"""Every database runs an approved image, fixed well enough that a restore gets the same one."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from common import ROOT, parse_docs  # noqa: E402
from scripts.ci.tests.postgres_image import approved  # noqa: E402

DIGEST = "@sha256:" + "a" * 64
STOCK = "ghcr.io/cloudnative-pg/postgresql:"


def clusters():
    """(name, image) of every CNPG Cluster manifest in the tree."""
    for path in sorted((ROOT / "cluster").rglob("*.yaml")):
        text = path.read_text(encoding="utf-8")
        if "apiVersion: postgresql.cnpg.io/v1" not in text:
            continue
        for doc in parse_docs(text):
            if doc.get("kind") == "Cluster":
                yield doc["metadata"]["name"], doc["spec"].get("imageName", "")


class DatabaseImagePins(unittest.TestCase):
    def test_every_cluster_in_the_tree_runs_an_approved_image(self):
        found = dict(clusters())
        self.assertGreaterEqual(set(found), {"keycloak-pg", "filer-meta-pg", "immich-pg", "lakehouse-pg",
                                             "screener-pg"})
        self.assertEqual({n: i for n, i in found.items() if not approved(n, i)}, {})

    def test_the_images_the_upgrade_moves_through_are_approved(self):
        for cluster, image in (("keycloak-pg", STOCK + "18.7-minimal-bookworm" + DIGEST),
                               ("keycloak-pg", STOCK + "18.7-minimal-trixie" + DIGEST),
                               ("immich-pg", "ghcr.io/tensorchord/cloudnative-vectorchord:18-1.1.1"),
                               ("immich-pg", STOCK + "18.7-minimal-trixie" + DIGEST)):
            with self.subTest(image=image):
                self.assertTrue(approved(cluster, image))

    def test_an_unapproved_image_is_refused(self):
        for cluster, image in (("keycloak-pg", STOCK + "17.11-minimal-bookworm" + DIGEST),
                               ("keycloak-pg", STOCK + "19.0-minimal-trixie" + DIGEST),
                               ("keycloak-pg", STOCK + "16.15-minimal-trixie" + DIGEST),
                               ("keycloak-pg", STOCK + "18.7-standard-trixie" + DIGEST),
                               ("keycloak-pg", STOCK + "18.7-minimal-trixie"),
                               ("keycloak-pg", "ghcr.io/tensorchord/cloudnative-vectorchord:18-1.1.1"),
                               ("immich-pg", "ghcr.io/tensorchord/cloudnative-vectorchord:19-1.1.1"),
                               ("keycloak-pg", "")):
            with self.subTest(cluster=cluster, image=image):
                self.assertFalse(approved(cluster, image))


if __name__ == "__main__":
    unittest.main()
