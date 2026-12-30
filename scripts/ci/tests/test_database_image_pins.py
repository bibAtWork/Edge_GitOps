"""Every PostgreSQL version in the tree is on the list, and every database pin restores the same."""
from pathlib import Path
import re
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from common import ROOT, parse_docs  # noqa: E402
from scripts.ci.tests.postgres_image import (ALLOWED, CLIENT, STOCK, VECTORCHORD_IMAGE, allowed,  # noqa: E402
                                             approved, unlisted)

DIGEST = "@sha256:" + "a" * 64
LIST = {"matchPackageNames": [STOCK, VECTORCHORD_IMAGE, CLIENT], "allowedVersions": "/^(16|18)([.-]|$)/"}
MAJORS = allowed({"packageRules": [LIST]})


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
                                             "screener-pg", "value-screener-pg"})
        self.assertEqual({n: i for n, i in found.items() if not approved(n, i)}, {})

    def test_no_file_in_the_tree_names_a_major_outside_the_list(self):
        found = {}
        for path in sorted((ROOT / "cluster").rglob("*.yaml")):
            text = path.read_text(encoding="utf-8")
            # Comments name images that once ran.
            code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
            outside = unlisted(code, ALLOWED)
            if outside:
                found[path.relative_to(ROOT).as_posix()] = outside
        self.assertEqual(found, {})

    def test_a_server_or_client_outside_the_list_is_found(self):
        for reference in (STOCK + ":19.0-minimal-trixie", VECTORCHORD_IMAGE + ":17-1.1.1",
                          CLIENT + ":17-alpine", CLIENT + ":160-alpine"):
            with self.subTest(reference=reference):
                self.assertEqual(unlisted(f"    image: {reference}\n", MAJORS), [reference])
        self.assertEqual(unlisted(f"image: {CLIENT}:18-alpine\nimageName: {STOCK}:16.15{DIGEST}\n", MAJORS), [])

    def test_one_rule_lists_the_majors_of_every_postgresql_image(self):
        partial = dict(LIST, matchPackageNames=[STOCK])
        for rules in ([], [partial], [LIST, partial], [LIST, dict(LIST)]):
            with self.subTest(rules=len(rules)), self.assertRaises(ValueError):
                allowed({"packageRules": rules})

    def test_the_list_is_one_renovate_can_evaluate(self):
        # Renovate matches with RE2, which has no lookaround or backreferences.
        self.assertIsNone(re.search(r"\(\?[=!<]|\\[1-9]", ALLOWED.pattern))

    def test_the_shapes_the_upgrade_moves_through_are_approved(self):
        for cluster, image in (("keycloak-pg", STOCK + ":18.7-minimal-bookworm" + DIGEST),
                               ("keycloak-pg", STOCK + ":18.7-minimal-trixie" + DIGEST),
                               ("immich-pg", VECTORCHORD_IMAGE + ":18-1.1.1"),
                               ("immich-pg", STOCK + ":18.7-minimal-trixie" + DIGEST)):
            with self.subTest(image=image):
                self.assertTrue(approved(cluster, image, MAJORS))

    def test_an_unapproved_image_is_refused(self):
        for cluster, image in (("keycloak-pg", STOCK + ":17.11-minimal-bookworm" + DIGEST),
                               ("keycloak-pg", STOCK + ":19.0-minimal-trixie" + DIGEST),
                               ("keycloak-pg", STOCK + ":18.7-standard-trixie" + DIGEST),
                               ("keycloak-pg", STOCK + ":18.7-minimal-trixie"),
                               ("keycloak-pg", VECTORCHORD_IMAGE + ":18-1.1.1"),
                               ("immich-pg", VECTORCHORD_IMAGE + ":19-1.1.1"),
                               ("keycloak-pg", "")):
            with self.subTest(cluster=cluster, image=image):
                self.assertFalse(approved(cluster, image, MAJORS))


if __name__ == "__main__":
    unittest.main()
