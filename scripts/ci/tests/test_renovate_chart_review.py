from copy import deepcopy
from pathlib import Path
import unittest

import yaml

from scripts.ci.renovate_chart_review import MANIFEST, normalize, validate_upgrade


ROOT = Path(__file__).resolve().parents[3]


class ReviewedChartTest(unittest.TestCase):
    def test_same_major_version_only(self):
        previous = yaml.safe_load((ROOT / MANIFEST).read_text(encoding="utf-8"))
        after = deepcopy(previous)
        after["spec"]["chart"]["spec"]["version"] = "5.2.0"
        self.assertEqual(validate_upgrade(previous, after), "5.2.0")
        after["spec"]["values"]["image"]["tag"] = "v2.0.0"
        with self.assertRaisesRegex(ValueError, "more than"):
            validate_upgrade(previous, after)

    def test_major_remains_held(self):
        previous = yaml.safe_load((ROOT / MANIFEST).read_text(encoding="utf-8"))
        after = deepcopy(previous)
        after["spec"]["chart"]["spec"]["version"] = "6.0.0"
        with self.assertRaisesRegex(ValueError, "same-major"):
            validate_upgrade(previous, after)

    def test_comparison_keeps_selectors_and_rejects_unexpected_objects(self):
        pod_spec = {"metadata": {"labels": {"app.kubernetes.io/version": "5.1.0"}}}
        daemonset = {
            "kind": "DaemonSet",
            "metadata": {"name": "node-exporter"},
            "spec": {"selector": {"matchLabels": {"app.kubernetes.io/version": "5.1.0"}}, "template": pod_spec},
        }
        documents = [daemonset, {"kind": "Service", "metadata": {"name": "node-exporter"}},
                     {"kind": "ServiceAccount", "metadata": {"name": "node-exporter"}}]
        baseline = normalize(yaml.safe_dump_all(documents))
        pod_spec["metadata"]["labels"]["app.kubernetes.io/version"] = "5.2.0"
        self.assertEqual(normalize(yaml.safe_dump_all(documents)), baseline)
        daemonset["spec"]["selector"]["matchLabels"]["app.kubernetes.io/version"] = "5.2.0"
        self.assertNotEqual(normalize(yaml.safe_dump_all(documents)), baseline)
        documents.append({"kind": "ClusterRole", "metadata": {"name": "unexpected"}})
        with self.assertRaisesRegex(ValueError, "Unexpected"):
            normalize(yaml.safe_dump_all(documents))
