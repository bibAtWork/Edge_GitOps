"""Restoring a database must follow the database, also across a major upgrade.

A major upgrade changes a cluster's image and the directory it archives into. Anything in the
recovery workflows that writes either of them down keeps restoring the old one and fails on the
next restore, which may be the one that matters.
"""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from common import ROOT, kustomize, parse_docs  # noqa: E402


def template(docs, workflow, name):
    doc = next(d for d in docs if d.get("kind") == "WorkflowTemplate" and d["metadata"]["name"] == workflow)
    return next(t for t in doc["spec"]["templates"] if t["name"] == name)


class DatabaseRestore(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        text, error = kustomize(ROOT / "cluster/base/infrastructure/37-backup-system/deferred")
        if error:
            raise AssertionError(error)
        cls.docs = parse_docs(text)

    def test_a_recovery_point_is_staged_from_the_directory_the_cluster_archives_into(self):
        backup = template(self.docs, "cnpg-dataset", "backup")
        self.assertIn("parameters.serverName}", backup["container"]["args"][0])
        self.assertIn('echo "${SERVER:-$CL}" > /tmp/out/server-name', backup["container"]["args"][0])
        fetch = template(self.docs, "cnpg-dataset", "stage")["initContainers"][0]["args"][0]
        self.assertIn('SRV="{{inputs.parameters.server-name}}"', fetch)
        self.assertIn('SRC="local:$BUCKET/postgres/$SRV"', fetch)
        # Filed under the cluster's name, which is where every restore looks.
        self.assertIn('rclone copy --transfers 1 --checkers 2 "$SRC/base/$ID" "/stage/$CL/base/$ID"', fetch)
        protect = template(self.docs, "recovery-point", "protect-cnpg")
        stage = next(s for group in protect["steps"] for s in group if s["name"] == "stage")
        self.assertIn({"name": "server-name", "value": "{{steps.backup.outputs.parameters.server-name}}"},
                      stage["arguments"]["parameters"])

    def test_point_in_time_drills_read_the_image_and_server_name_of_their_database(self):
        for drill, cluster in (("drill-pitr", "keycloak-pg"), ("drill-screener-pitr", "screener-pg"),
                               ("drill-lakehouse-pitr", "lakehouse-pg")):
            script = template(self.docs, drill, "recover")["container"]["args"][0]
            with self.subTest(drill=drill):
                self.assertIn("imageName: $IMAGE", script)
                self.assertIn(f"serverName: ${{SERVER:-{cluster}}}", script)


if __name__ == "__main__":
    unittest.main()
