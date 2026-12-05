"""Grafana's Helm chart evaluates alerting values with Go's tpl function."""

import unittest
from pathlib import Path
import re

import yaml

from scripts.ci.common import GRAFANA, grafana_alert_groups


ROOT = Path(__file__).resolve().parents[3]


class GrafanaAlertTemplateSafety(unittest.TestCase):
    def test_alert_rule_uids_fit_grafana_limit(self):
        groups = grafana_alert_groups()
        offenders = [f"{group['name']}/{rule['uid']}" for group in groups
                     for rule in group["rules"] if len(rule["uid"]) > 40]
        self.assertEqual(offenders, [])

    def test_alert_rules_contain_no_unescaped_go_templates(self):
        groups = grafana_alert_groups()

        # The chart calls tpl(toYaml(rules)) before Grafana sees the file.
        # A Grafana annotation like {{ $labels.instance }} is therefore parsed
        # by Helm first and fails the whole release upgrade. Existing Grafana
        # templates use the Helm-escaped form {{ "{{" }} $labels... instead.
        unescaped = re.compile(r"\{\{\s+\$(?:labels|values|value)\b")
        offenders = [
            f"{group['name']}/{rule['uid']}/{field}"
            for group in groups
            for rule in group["rules"]
            for field, value in rule.get("annotations", {}).items()
            if unescaped.search(value)
        ]
        self.assertEqual(offenders, [])


class GrafanaDashboardProvisioning(unittest.TestCase):
    def test_dashboard_configmap_is_distinct_from_the_helm_owned_map(self):
        release = yaml.safe_load((GRAFANA / "helmrelease.yaml").read_text(encoding="utf-8"))
        kustomization = yaml.safe_load((GRAFANA / "kustomization.yaml").read_text(encoding="utf-8"))
        release_name = release["spec"].get("releaseName", release["metadata"]["name"])
        generated_maps = {
            generator["name"]: generator
            for generator in kustomization["configMapGenerator"]
        }
        dashboard_maps = release["spec"]["values"]["dashboardsConfigMaps"]
        self.assertIn("default", dashboard_maps)
        for provider, name in dashboard_maps.items():
            self.assertNotEqual(name, f"{release_name}-dashboards-{provider}")
            self.assertIn(name, generated_maps)
            self.assertEqual(generated_maps[name]["namespace"], release["metadata"]["namespace"])
            self.assertTrue(generated_maps[name]["options"]["disableNameSuffixHash"])


if __name__ == "__main__":
    unittest.main()
