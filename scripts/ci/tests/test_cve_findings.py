"""The report says what an update fixes and introduces, not only the highest score."""
import importlib.util
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "scripts/ci"))
import cve_findings  # noqa: E402
import upgrade_readiness as readiness  # noqa: E402

SPEC = importlib.util.spec_from_file_location("pr_image_gate_findings", ROOT / "scripts/pr-image-gate.py")
GATE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(GATE)

OLD, NEW = "ghcr.io/x/app:v1.0.0", "ghcr.io/x/app:v1.1.0"


def vulnerability(ident, severity, score=9.8):
    return {"VulnerabilityID": ident, "Severity": severity, "CVSS": {"nvd": {"V3Score": score}}}


def trivy_report(*items):
    return {"Results": [{"Vulnerabilities": list(items)}]}


class Compare(unittest.TestCase):
    def test_an_update_with_the_same_highest_score_still_shows_what_it_fixes(self):
        fixed, introduced, still_open = cve_findings.compare(
            {"CVE-1": "CRITICAL", "CVE-2": "HIGH"}, {"CVE-1": "CRITICAL", "CVE-3": "HIGH"})
        self.assertEqual((fixed, introduced, still_open),
                         ({"CVE-2": "HIGH"}, {"CVE-3": "HIGH"}, {"CVE-1": "CRITICAL"}))

    def test_a_side_that_was_not_scanned_is_not_a_fix(self):
        self.assertIsNone(cve_findings.compare({"CVE-1": "HIGH"}, None))
        self.assertIsNone(cve_findings.compare(None, {}))
        section = cve_findings.section([("app", None)])
        self.assertIn("| app | not established | not established | not established |", section)

    def test_one_id_in_two_packages_counts_once_with_its_worst_severity(self):
        found = cve_findings.from_trivy(trivy_report(
            vulnerability("CVE-1", "CRITICAL"), vulnerability("CVE-1", "HIGH"), vulnerability("CVE-2", "LOW")))
        self.assertEqual(found, {"CVE-1": "CRITICAL"})

    def test_several_sources_need_all_of_them(self):
        self.assertIsNone(cve_findings.union({"CVE-1": "HIGH"}, None))
        self.assertEqual(cve_findings.union({"CVE-1": "HIGH"}, {"CVE-1": "CRITICAL"}), {"CVE-1": "CRITICAL"})

    def test_a_long_list_is_cut_and_keeps_the_critical_ids(self):
        found = {f"CVE-{number:03}": "HIGH" for number in range(40)}
        found["CVE-999"] = "CRITICAL"
        text = cve_findings.listed(found)
        self.assertTrue(text.startswith("**CVE-999**, CVE-000"))
        self.assertTrue(text.endswith(f"and {41 - cve_findings.SHOWN} more"))
        self.assertEqual(text.count("CVE-"), cve_findings.SHOWN)


class ImageReport(unittest.TestCase):
    def setUp(self):
        cve_findings.SEEN.clear()
        self.addCleanup(cve_findings.SEEN.clear)

    def scan(self, reports):
        def run(command, **_):
            image = command[-1]
            if image not in reports:
                return SimpleNamespace(returncode=1, stdout="", stderr="")
            return SimpleNamespace(returncode=0, stdout=json.dumps(reports[image]), stderr="")

        pair = {"kind": "static", "path": "p", "old": OLD, "new": NEW}
        with mock.patch.object(GATE.subprocess, "run", side_effect=run), \
                mock.patch.object(GATE, "better_candidate", return_value=(True, "latest")):
            verdict = GATE.evaluate({"pairs": [pair]}, "trivy", "crane", ["minor-update"])
        return GATE.markdown({}, verdict)

    def test_the_comment_names_fixed_and_introduced_findings(self):
        text = self.scan({OLD: trivy_report(vulnerability("CVE-1", "CRITICAL"), vulnerability("CVE-2", "HIGH")),
                          NEW: trivy_report(vulnerability("CVE-1", "CRITICAL"), vulnerability("CVE-3", "HIGH"))})
        self.assertIn("| `app` `v1.0.0` → `v1.1.0` | 1 (0 critical, 1 high) | 1 (0 critical, 1 high) "
                      "| 1 (1 critical, 0 high) |", text)
        self.assertIn("- Fixed: CVE-2", text)
        self.assertIn("- Introduced: CVE-3", text)

    def test_an_image_that_could_not_be_scanned_shows_no_counts(self):
        text = self.scan({OLD: trivy_report(vulnerability("CVE-1", "HIGH"))})
        self.assertIn("| `app` `v1.0.0` → `v1.1.0` | not established |", text)
        self.assertNotIn("Fixed: CVE-1", text)


class UpgradeFindings(unittest.TestCase):
    def setUp(self):
        cve_findings.SEEN.clear()
        self.addCleanup(cve_findings.SEEN.clear)

    def test_kubernetes_findings_need_every_image(self):
        for repository in readiness.KUBERNETES_IMAGES[:-1]:
            cve_findings.SEEN[f"{repository}:v1.38.0"] = {}
        self.assertIsNone(readiness.release_findings("KUBERNETES_VERSION", "v1.38.0"))
        cve_findings.SEEN[f"{readiness.KUBERNETES_IMAGES[-1]}:v1.38.0"] = {"CVE-1": "HIGH"}
        self.assertEqual(readiness.release_findings("KUBERNETES_VERSION", "v1.38.0"), {"CVE-1": "HIGH"})

    def test_talos_findings_are_the_packages_and_the_advisories(self):
        cve_findings.SEEN[readiness.SBOM.format(tag="v1.15.0")] = {"CVE-1": "HIGH"}
        self.assertIsNone(readiness.release_findings("TALOS_VERSION", "v1.15.0"))
        advisories = [{"severity": "critical", "ghsa_id": "GHSA-a",
                       "vulnerabilities": [{"vulnerable_version_range": "<=1.15.0"}]},
                      {"severity": "low", "ghsa_id": "GHSA-b",
                       "vulnerabilities": [{"vulnerable_version_range": "<=1.15.0"}]}]
        cve_findings.SEEN[f"{readiness.ADVISORIES}#v1.15.0"] = readiness.advisory_findings("v1.15.0", advisories)
        self.assertEqual(readiness.release_findings("TALOS_VERSION", "v1.15.0"),
                         {"CVE-1": "HIGH", "GHSA-a": "CRITICAL"})

    def test_the_upgrade_section_compares_the_pinned_with_the_proposed_release(self):
        for release, found in (("v1.37.4", {"CVE-1": "HIGH"}), ("v1.37.5", {})):
            for repository in readiness.KUBERNETES_IMAGES:
                cve_findings.SEEN[f"{repository}:{release}"] = found
        text = cve_findings.section(readiness.changes([("KUBERNETES_VERSION", "v1.37.4", "v1.37.5")]))
        self.assertIn("| `KUBERNETES_VERSION` `v1.37.4` → `v1.37.5` | 1 (0 critical, 1 high) | 0 | 0 |", text)


if __name__ == "__main__":
    unittest.main()
