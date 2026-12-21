"""Keep the filer metadata restore image compatible with its database."""
from pathlib import Path
import unittest

import yaml

from scripts.ci.tests.postgres_image import PINNED


ROOT = Path(__file__).resolve().parents[3]


def source(path):
    full_path = ROOT / path
    if str(full_path).startswith("C:"):
        full_path = Path("\\\\?\\" + str(full_path))
    return full_path.read_text()


class FilerPgImage(unittest.TestCase):
    def test_live_cluster_and_aws_restore_drill_use_scanned_image(self):
        cluster = yaml.safe_load(source("cluster/base/infrastructure/01-seaweedfs/deferred/filer-metadata-pg-cluster.yaml"))
        image = cluster["spec"]["imageName"]
        self.assertRegex(image, PINNED)
        drill = source("cluster/base/infrastructure/37-backup-system/deferred/workflow-templates/drill-filer-aws.yaml")
        self.assertIn(f"imageName: {image}", drill)


if __name__ == "__main__":
    unittest.main()
