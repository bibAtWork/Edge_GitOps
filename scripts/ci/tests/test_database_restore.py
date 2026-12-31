"""Restoring a database must follow the database, also across a major upgrade.

A major upgrade changes a cluster's image and the directory it archives into. Anything in the
recovery workflows that writes either of them down keeps restoring the old one and fails on the
next restore, which may be the one that matters.
"""
from pathlib import Path
import re
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from common import ROOT, kustomize, parse_docs  # noqa: E402

# A server image of either kind a cluster here runs on, written out rather than read.
WRITTEN_IMAGE = re.compile(r"imageName:\s*[\"']?(ghcr\.io/\S*(?:postgresql|vectorchord)\S*)")


def scripts(docs):
    """(template name, script) for every container in every WorkflowTemplate."""
    for doc in docs:
        if doc.get("kind") != "WorkflowTemplate":
            continue
        for template in doc["spec"]["templates"]:
            for container in template.get("initContainers", []) + [template.get("container", {})]:
                for arg in container.get("args", []):
                    yield f"{doc['metadata']['name']}/{template['name']}", arg


def written_images(docs):
    return sorted({name for name, script in scripts(docs) if WRITTEN_IMAGE.search(script)})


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

    def test_no_recovery_workflow_writes_a_server_image_down(self):
        self.assertEqual(written_images(self.docs), [])

    def test_a_written_server_image_is_found(self):
        for image in ("ghcr.io/cloudnative-pg/postgresql:16.15-minimal-bookworm",
                      "'ghcr.io/tensorchord/cloudnative-vectorchord:17-1.1.1'"):
            docs = [{"kind": "WorkflowTemplate", "metadata": {"name": "d"},
                     "spec": {"templates": [{"name": "recover", "container": {
                         "args": [f"spec:\n  imageName: {image}\n"]}}]}}]
            with self.subTest(image=image):
                self.assertEqual(written_images(docs), ["d/recover"])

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
                               ("drill-lakehouse-pitr", "lakehouse-pg"),
                               ("drill-value-screener-pitr", "value-screener-pg")):
            script = template(self.docs, drill, "recover")["container"]["args"][0]
            with self.subTest(drill=drill):
                self.assertIn("imageName: $IMAGE", script)
                self.assertIn(f"serverName: ${{SERVER:-{cluster}}}", script)

    def test_every_cnpg_dataset_can_be_restored_from_aws(self):
        find = template(self.docs, "drill-cnpg-aws", "find")["container"]["args"][0]
        self.assertIn('$1 == ds && $3 == "cnpg"', find)
        restore = template(self.docs, "drill-cnpg-aws", "restore")
        steps = {s["name"]: s for group in restore["steps"] for s in group}
        # Image, extensions and checks come from the same templates the nightly restore test uses.
        self.assertEqual(steps["recover"]["templateRef"],
                         {"name": "cnpg-dataset", "template": "recover-scratch-cluster"})
        self.assertEqual(steps["checks"]["templateRef"], {"name": "cnpg-dataset", "template": "restore-checks"})
        recover = template(self.docs, "cnpg-dataset", "recover-scratch-cluster")["container"]["args"][0]
        self.assertIn('IMAGE="$(get \'{.spec.imageName}\')"', recover)
        self.assertIn("extensions: ${EXTENSIONS:-[]}", recover)


if __name__ == "__main__":
    unittest.main()
