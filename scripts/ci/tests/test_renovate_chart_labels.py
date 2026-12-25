"""A chart's major is not an application's: Renovate must label the two differently."""

import json
import re
import unittest
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[3]


def rules():
    return json.loads((ROOT / "renovate.json").read_text(encoding="utf-8"))["packageRules"]


def adding(label):
    return [rule for rule in rules() if label in rule.get("addLabels", [])
            and rule.get("matchUpdateTypes") == ["major"]]


def oci_charts():
    """Names of the charts published as OCI artifacts, as the cluster's HelmReleases use them."""
    repositories, releases = {}, []
    for path in (ROOT / "cluster").rglob("*.yaml"):
        for document in yaml.safe_load_all(path.read_text(encoding="utf-8")):
            if not isinstance(document, dict):
                continue
            if document.get("kind") == "HelmRepository":
                repositories[document["metadata"]["name"]] = document["spec"]
            if document.get("kind") == "HelmRelease":
                releases.append(document["spec"].get("chart", {}).get("spec", {}))
    return {f"{repositories[c['sourceRef']['name']]['url'][len('oci://'):]}/{c['chart']}"
            for c in releases if c and repositories.get(c["sourceRef"]["name"], {}).get("type") == "oci"}


def names(pattern, package):
    return bool(re.search(pattern.strip("!").strip("/"), package))


class ChartLabelTests(unittest.TestCase):
    def test_only_images_and_tools_are_held_as_major_updates(self):
        [rule] = adding("major-update")
        self.assertEqual(rule["matchDatasources"], ["!helm"])
        self.assertTrue(all(pattern.startswith("!") for pattern in rule["matchPackageNames"]))

    def test_every_chart_major_enters_the_merge_policy(self):
        chart_rules = adding("chart-major")
        self.assertEqual(len(chart_rules), 2)
        for rule in chart_rules:
            self.assertIn("minor-update", rule["addLabels"])
            self.assertNotIn("major-update", rule["addLabels"])

    def test_every_oci_chart_is_named_in_both_rules(self):
        [images] = adding("major-update")
        [by_name] = [rule for rule in adding("chart-major") if "matchPackageNames" in rule]
        charts = oci_charts()
        self.assertTrue(charts)
        for chart in charts:
            with self.subTest(chart):
                self.assertTrue(any(names(p, chart) for p in images["matchPackageNames"]))
                self.assertTrue(any(names(p, chart) for p in by_name["matchPackageNames"]))


if __name__ == "__main__":
    unittest.main()
