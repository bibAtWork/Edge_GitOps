"""Keep Keycloak recovery images compatible with the deployed database."""
from pathlib import Path
import unittest

import yaml

from scripts.ci.tests.postgres_image import PINNED


ROOT = Path(__file__).resolve().parents[3]


def source(path):
    full_path = ROOT / path
    # The CI runner uses short paths; this also supports Windows worktrees.
    if str(full_path).startswith("C:"):
        full_path = Path("\\\\?\\" + str(full_path))
    return full_path.read_text()


class KeycloakPgImage(unittest.TestCase):
    def test_live_cluster_and_both_restore_drills_use_scanned_image(self):
        cluster = yaml.safe_load(source("cluster/base/infrastructure/26-keycloak/deferred/postgres-cluster.yaml"))
        image = cluster["spec"]["imageName"]
        self.assertRegex(image, PINNED)
        for path in (
            "cluster/base/infrastructure/37-backup-system/deferred/workflow-templates/drill-pitr.yaml",
            "cluster/base/infrastructure/37-backup-system/deferred/workflow-templates/drill-keycloak-aws.yaml",
        ):
            with self.subTest(path=path):
                self.assertIn(f"imageName: {image}", source(path))


if __name__ == "__main__":
    unittest.main()
