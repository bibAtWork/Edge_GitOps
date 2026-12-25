"""The gate holds major version steps for a person and lets everything below them merge."""

import importlib.util
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch


MODULE_PATH = Path(__file__).resolve().parents[2] / "pr-image-gate.py"
SPEC = importlib.util.spec_from_file_location("pr_image_gate_critical", MODULE_PATH)
GATE = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = GATE
SPEC.loader.exec_module(GATE)


class CriticalPatchPolicyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.patterns = GATE.critical_file_patterns()

    def changes(self, file, before, after):
        return GATE.critical_version_changes(file, [before], [after], self.patterns)

    def test_renovate_labels_only_immich_and_paperless_majors_for_review(self):
        config = json.loads((MODULE_PATH.parents[1] / "renovate.json").read_text(encoding="utf-8"))
        rule = next(rule for rule in config["packageRules"] if rule.get("description", "").startswith(
            "Major-only Immich and Paperless manifests:"))
        self.assertEqual(rule["matchUpdateTypes"], ["major"])
        self.assertEqual(rule["addLabels"], ["manual-review"])
        paths = ("cluster/base/infrastructure/16-immich/helmrelease.yaml",
                 "cluster/base/infrastructure/17-paperless-ngx/deployment.yaml")
        for path in paths:
            self.assertFalse(any(pattern.search(path) for pattern in self.patterns))
            self.assertTrue(any(pattern.search(path) for pattern in GATE.major_only_file_patterns()))

    def test_a_chart_version_holds_nothing_unless_it_goes_back(self):
        file = "cluster/base/infrastructure/01-seaweedfs/helmrelease.yaml"
        before = {"kind": "HelmRelease", "metadata": {"name": "seaweedfs"},
                  "spec": {"chart": {"spec": {"version": "4.48.0"}}}}
        after = {"kind": "HelmRelease", "metadata": {"name": "seaweedfs"},
                 "spec": {"chart": {"spec": {"version": "4.51.0"}}}}
        for version in ("4.51.0", "5.0.0", "v11.0.0"):
            after["spec"]["chart"]["spec"]["version"] = version
            with self.subTest(version):
                self.assertEqual(self.changes(file, before, after), [])
        # A step back is not an update at any size.
        for version in ("4.47.0", "3.0.0", "latest"):
            after["spec"]["chart"]["spec"]["version"] = version
            with self.subTest(version):
                self.assertEqual(len(self.changes(file, before, after)), 1)

    def test_an_unrendered_chart_major_waits_for_a_person(self):
        chart = {"release": "grafana", "from": "10.5.15", "to": "11.0.0", "rendered": False}
        held = GATE.evaluate({"chart_majors": [chart]}, "trivy", "crane", ["minor-update", "chart-major"])
        self.assertFalse(held["merge"])
        self.assertIn("could not be rendered", held["blockers"][0])
        chart["rendered"] = True
        passed = GATE.evaluate({"chart_majors": [chart]}, "trivy", "crane", ["minor-update", "chart-major"])
        self.assertTrue(passed["merge"])

    def test_a_chart_ahead_of_a_pinned_image_is_reported_and_holds_nothing(self):
        rows = [{"release": "zot", "from": "0.2.2", "to": "1.0.0", "appVersion": version, "path": "tag",
                 "pin": "v2.1.24", "verdict": verdict, "detail": ""}
                for version, verdict in (("v3.0.0", "behind"), (None, "unresolved"), ("x", "unorderable"))]
        verdict = GATE.evaluate({"appversion": rows}, "trivy", "crane", ["minor-update"])
        self.assertEqual((verdict["merge"], verdict["blockers"]), (True, []))
        report = GATE.markdown({"appversion": rows}, verdict)
        self.assertIn("is **behind**", report)

    def test_an_image_major_inside_a_chart_update_is_still_held(self):
        pair = {"kind": "rendered", "path": "app:ghcr.io/x/app", "old": "ghcr.io/x/app:v2.9.0",
                "new": "ghcr.io/x/app:v3.0.0"}
        with patch.object(GATE, "scan_image", return_value=0.0):
            verdict = GATE.evaluate({"pairs": [pair]}, "trivy", "crane", ["minor-update", "chart-major"])
        self.assertFalse(verdict["merge"])
        self.assertIn("major version step", verdict["blockers"][0])

    def test_only_a_critical_image_major_requires_review(self):
        file = "cluster/base/infrastructure/05-cilium/helmrelease.yaml"
        before = {"kind": "HelmRelease", "metadata": {"name": "cilium"},
                  "spec": {"values": {"image": {"tag": "v1.20.4"}}}}
        after = {"kind": "HelmRelease", "metadata": {"name": "cilium"},
                 "spec": {"values": {"image": {"tag": "v1.21.0"}}}}
        self.assertEqual(self.changes(file, before, after), [])
        after["spec"]["values"]["image"]["tag"] = "v2.0.0"
        self.assertEqual(len(self.changes(file, before, after)), 1)

    def test_a_newer_rebuild_of_a_release_tag_is_a_patch_step(self):
        file = "cluster/base/infrastructure/32-longhorn/helmrelease.yaml"
        tag = lambda value: {"kind": "HelmRelease", "metadata": {"name": "longhorn"},
                             "spec": {"values": {"image": {"csi": {"attacher": {"tag": value}}}}}}
        old = "v4.13.1-20261126"
        self.assertEqual(self.changes(file, tag(old), tag("v4.13.1-20261210")), [])
        # The plain release tag is the oldest build of its release.
        self.assertEqual(self.changes(file, tag("v4.13.1"), tag("v4.13.1-20261210")), [])
        self.assertEqual(self.changes(file, tag(old), tag("v4.13.2-20260101")), [])
        # A rebuild that goes back, or a step to another major, still needs review.
        self.assertEqual(len(self.changes(file, tag("v4.13.1-20261210"), tag(old))), 1)
        self.assertEqual(self.changes(file, tag(old), tag("v4.14.0-20261210")), [])
        self.assertEqual(len(self.changes(file, tag(old), tag("v5.0.0-20261210"))), 1)
        # A tag that merely resembles a rebuild is not one.
        self.assertEqual(len(self.changes(file, tag("v4.13.1-rc1"), tag("v5.0.0-rc1"))), 1)
        self.assertEqual(self.changes(file, tag("v4.13.1-rc1"), tag("v4.13.1-rc1")), [])

    def test_postgresql_two_part_maintenance_release_is_patch(self):
        file = "cluster/base/applications/lakehouse/deferred/postgres.yaml"
        image = "ghcr.io/cloudnative-pg/postgresql:16.15-minimal-bookworm"
        before = {"kind": "Cluster", "metadata": {"name": "lakehouse-pg"},
                  "spec": {"imageName": image + "@sha256:old"}}
        after = {"kind": "Cluster", "metadata": {"name": "lakehouse-pg"},
                 "spec": {"imageName": image.replace("16.15", "16.16") + "@sha256:new"}}
        self.assertEqual(self.changes(file, before, after), [])
        after["spec"]["imageName"] = image.replace("16.15", "17.0")
        self.assertEqual(len(self.changes(file, before, after)), 1)
        # A new digest of the same release is not a major step.
        after["spec"]["imageName"] = image + "@sha256:new"
        self.assertEqual(self.changes(file, before, after), [])
        # Releases are read on the newer Debian too.
        trixie = "ghcr.io/cloudnative-pg/postgresql:18.6-minimal-trixie"
        before["spec"]["imageName"] = trixie + "@sha256:old"
        after["spec"]["imageName"] = trixie.replace("18.6", "18.7") + "@sha256:new"
        self.assertEqual(self.changes(file, before, after), [])

    def test_only_an_admin_talos_major_requires_review(self):
        file = "bootstrap/ansible/group_vars/all.yml"
        before = {"talosctl_version": "1.14.4"}
        after = {"talosctl_version": "1.15.0"}
        self.assertEqual(self.changes(file, before, after), [])
        after["talosctl_version"] = "2.0.0"
        self.assertEqual(len(self.changes(file, before, after)), 1)

    def test_an_alerting_grafana_chart_major_needs_no_review_of_its_number(self):
        file = "cluster/base/infrastructure/04-grafana/helmrelease.yaml"
        before = {"kind": "HelmRelease", "metadata": {"name": "grafana"},
                  "spec": {"chart": {"spec": {"version": "10.2.0"}}}}
        after = {"kind": "HelmRelease", "metadata": {"name": "grafana"},
                 "spec": {"chart": {"spec": {"version": "11.0.0"}}}}
        self.assertEqual(self.changes(file, before, after), [])

    def test_only_a_resource_metrics_major_requires_review(self):
        file = "cluster/base/infrastructure/29-metrics-server/helmrelease.yaml"
        before = {"kind": "HelmRelease", "metadata": {"name": "metrics-server"},
                  "spec": {"values": {"image": {"tag": "v0.8.1"}}}}
        after = {"kind": "HelmRelease", "metadata": {"name": "metrics-server"},
                 "spec": {"values": {"image": {"tag": "v0.9.1"}}}}
        self.assertEqual(self.changes(file, before, after), [])
        after["spec"]["values"]["image"]["tag"] = "v1.0.0"
        self.assertEqual(len(self.changes(file, before, after)), 1)

    def test_immich_chart_and_app_minor_allowed_but_major_requires_review(self):
        file = "cluster/base/infrastructure/16-immich/helmrelease.yaml"
        before = {"kind": "HelmRelease", "metadata": {"name": "immich"},
                  "spec": {"chart": {"spec": {"version": "0.13.4"}},
                           "values": {"controllers": {"main": {"containers": {
                               "main": {"image": {"tag": "v3.3.6"}}}}}}}}
        after = {"kind": "HelmRelease", "metadata": {"name": "immich"},
                 "spec": {"chart": {"spec": {"version": "0.14.0"}},
                          "values": {"controllers": {"main": {"containers": {
                              "main": {"image": {"tag": "v3.4.0"}}}}}}}}
        self.assertEqual(self.changes(file, before, after), [])
        after["spec"]["values"]["controllers"]["main"]["containers"]["main"]["image"]["tag"] = "v4.0.0"
        self.assertEqual(len(self.changes(file, before, after)), 1)
        after["spec"]["chart"]["spec"]["version"] = "1.0.0"
        self.assertEqual(len(self.changes(file, before, after)), 1)

    def test_immich_vectorchord_minor_allowed_but_major_requires_review(self):
        file = "cluster/base/infrastructure/16-immich/deferred/postgres-cluster.yaml"
        before = {"kind": "Cluster", "metadata": {"name": "immich-pg"},
                  "spec": {"imageName": "ghcr.io/tensorchord/cloudnative-vectorchord:17-1.1.1"}}
        after = {"kind": "Cluster", "metadata": {"name": "immich-pg"},
                 "spec": {"imageName": "ghcr.io/tensorchord/cloudnative-vectorchord:17-1.2.0"}}
        self.assertEqual(self.changes(file, before, after), [])
        after["spec"]["imageName"] = "ghcr.io/tensorchord/cloudnative-vectorchord:17-2.0.0"
        self.assertEqual(len(self.changes(file, before, after)), 1)
        after["spec"]["imageName"] = "ghcr.io/tensorchord/cloudnative-vectorchord:18-1.2.0"
        self.assertEqual(len(self.changes(file, before, after)), 1)

    def test_paperless_minor_allowed_but_major_requires_review(self):
        file = "cluster/base/infrastructure/17-paperless-ngx/deployment.yaml"
        before = {"kind": "Deployment", "metadata": {"name": "paperless-ngx"},
                  "spec": {"template": {"spec": {"containers": [
                      {"image": "ghcr.io/paperless-ngx/paperless-ngx:3.4.2"}]}}}}
        after = {"kind": "Deployment", "metadata": {"name": "paperless-ngx"},
                 "spec": {"template": {"spec": {"containers": [
                     {"image": "ghcr.io/paperless-ngx/paperless-ngx:3.5.0"}]}}}}
        self.assertEqual(self.changes(file, before, after), [])
        after["spec"]["template"]["spec"]["containers"][0]["image"] = "ghcr.io/paperless-ngx/paperless-ngx:4.0.0"
        self.assertEqual(len(self.changes(file, before, after)), 1)

    def test_gate_refuses_a_critical_major_before_its_label_arrives(self):
        change = {"file": "cluster/base/infrastructure/01-seaweedfs/helmrelease.yaml",
                  "path": "HelmRelease/seaweedfs.spec.chart.spec.version",
                  "old": "4.48.0", "new": "5.0.0"}
        verdict = GATE.evaluate({"critical_changes": [change]}, "unused", "unused",
                                ["minor-update"])
        self.assertFalse(verdict["merge"])
        self.assertIn("requires review under the version policy", verdict["blockers"][0])

    def test_pinned_tag_and_digest_are_ordered_without_changing_the_scan_target(self):
        repository = "docker.io/dagster/dagster-k8s"
        old = f"{repository}:1.13.30@sha256:" + "a" * 64
        new = f"{repository}:1.13.31@sha256:" + "b" * 64
        pair = {"old": old, "new": new, "kind": "static", "path": "Deployment/dagster"}
        with patch.object(GATE, "scan_image", return_value=8.8) as scan, \
                patch.object(GATE, "better_candidate", return_value=(True, "no better tag")):
            verdict = GATE.evaluate({"pairs": [pair]}, "trivy", "crane", ["minor-update"])
        self.assertTrue(verdict["merge"])
        self.assertTrue(verdict["still_high"])
        self.assertEqual([call.args[0] for call in scan.call_args_list], [old, new])

    def test_reference_preserves_digest_only_pins_and_registry_ports(self):
        repo = "registry.example:5000/team/image"
        digest = "sha256:" + "c" * 64
        self.assertEqual(GATE.split_ref(f"{repo}:1.2.3@{digest}"), (repo, "1.2.3"))
        self.assertEqual(GATE.split_ref(f"{repo}@{digest}"), (repo, digest))
        self.assertEqual(GATE.split_ref(repo), (repo, ""))

    def test_cvss_increase_blocks_even_when_both_images_are_high_severity(self):
        pair = {"old": "example.org/team/image:1.2.3", "new": "example.org/team/image:1.2.4",
                "kind": "static", "path": "Deployment/demo"}
        with patch.object(GATE, "scan_image", side_effect=[8.0, 8.8]):
            verdict = GATE.evaluate({"pairs": [pair]}, "trivy", "crane", ["minor-update"])
        self.assertFalse(verdict["merge"])
        self.assertFalse(verdict["security_clear"])
        self.assertIn("CVE posture worsens (8.0 -> 8.8)", str(verdict))

    def test_a_critical_component_merges_below_a_major_and_never_at_one(self):
        pair = {"old": "example.org/team/image:1.2.3", "new": "example.org/team/image:1.3.0",
                "kind": "static", "path": "Deployment/demo"}
        with patch.object(GATE, "scan_image", return_value=8.8), \
                patch.object(GATE, "better_candidate", return_value=(True, "no better tag")):
            verdict = GATE.evaluate({"pairs": [pair]}, "trivy", "crane", ["minor-update", "manual-review"])
            major = GATE.evaluate({"pairs": [pair]}, "trivy", "crane", ["security", "major-update"])
        self.assertTrue(verdict["security_clear"])
        self.assertTrue(verdict["merge"])
        self.assertFalse(major["merge"])
        self.assertIn("a major version needs a person", major["blockers"][0])

    def test_vectorchord_image_gate_orders_minor_and_blocks_major(self):
        old = "ghcr.io/tensorchord/cloudnative-vectorchord:17-1.1.1"
        pair = {"old": old, "new": "ghcr.io/tensorchord/cloudnative-vectorchord:17-1.2.0",
                "kind": "static", "path": "Cluster/immich-pg.spec.imageName"}
        with patch.object(GATE, "scan_image", return_value=0.0), \
                patch.object(GATE, "better_candidate", return_value=(True, "no better tag")):
            verdict = GATE.evaluate({"pairs": [pair]}, "unused", "unused", ["minor-update"])
            self.assertTrue(verdict["merge"])
            pair["new"] = "ghcr.io/tensorchord/cloudnative-vectorchord:17-2.0.0"
            verdict = GATE.evaluate({"pairs": [pair]}, "unused", "unused", ["minor-update"])
            self.assertFalse(verdict["merge"])


if __name__ == "__main__":
    unittest.main()
