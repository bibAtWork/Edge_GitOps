"""What the gate learns from a chart update: whether it is a chart major, and which images it runs."""

import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


MODULE_PATH = Path(__file__).resolve().parents[2] / "pr-image-gate.py"
SPEC = importlib.util.spec_from_file_location("pr_image_gate_charts", MODULE_PATH)
GATE = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = GATE
SPEC.loader.exec_module(GATE)

FILE = "cluster/base/infrastructure/04-grafana/helmrelease.yaml"


def manifest(version):
    return f"""apiVersion: helm.toolkit.fluxcd.io/v2
kind: HelmRelease
metadata: {{name: grafana, namespace: monitoring}}
spec:
  valuesFrom: [{{kind: ConfigMap, name: alert-rules}}]
  chart: {{spec: {{chart: grafana, version: {version}, sourceRef: {{name: grafana}}}}}}
"""


class ChartUpdateTests(unittest.TestCase):
    def gate(self, new_version, status="ok"):
        """Run main() over one chart update and return what it resolved."""
        renders = []

        def template(release, repos, helm):
            renders.append(release["spec"]["chart"]["spec"]["version"])
            return set(), status, ""

        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "result.json"
            argv = ["gate", "--base", "base", "--head", "head", "--json", str(out), "--quiet"]
            with patch.object(sys, "argv", argv), \
                    patch.object(GATE, "changed_yaml_files", return_value=[FILE]), \
                    patch.object(GATE, "git_show",
                                 lambda ref, path: manifest("10.5.15" if ref == "base" else new_version)), \
                    patch.object(GATE, "helm_repositories",
                                 return_value={"grafana": ("https://charts.invalid", False)}), \
                    patch.object(GATE, "render_release", template), \
                    patch.object(GATE, "chart_app_version", return_value=("12.0.0", "")):
                self.assertEqual(GATE.main(), 0)
            return json.loads(out.read_text(encoding="utf-8")), renders

    def test_a_chart_major_is_recorded_with_whether_its_images_were_seen(self):
        result, renders = self.gate("11.0.0")
        self.assertEqual(renders, ["10.5.15", "11.0.0"])
        self.assertEqual(result["chart_majors"],
                         [{"file": FILE, "release": "grafana", "from": "10.5.15", "to": "11.0.0",
                           "rendered": True}])
        self.assertFalse(self.gate("11.0.0", status="failed")[0]["chart_majors"][0]["rendered"])

    def test_a_smaller_chart_step_is_no_chart_major(self):
        self.assertEqual(self.gate("10.6.0")[0]["chart_majors"], [])

    def test_values_read_from_the_cluster_do_not_hide_a_chart_from_the_gate(self):
        hr = GATE.load_docs(manifest("11.0.0"))[0]
        rendered = subprocess.CompletedProcess([], 0, stdout="kind: Pod\nspec: {containers: [{image: a/b:1.0.0}]}\n",
                                               stderr="")
        with patch.object(GATE.subprocess, "run", return_value=rendered):
            images, status, _ = GATE.render_release(hr, {"grafana": ("https://charts.invalid", False)}, "helm")
        self.assertEqual((images, status), ({"a/b:1.0.0"}, "ok"))


if __name__ == "__main__":
    unittest.main()
