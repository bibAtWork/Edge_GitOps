import contextlib
import datetime as dt
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import upgrade_readiness as readiness  # noqa: E402
import upgrade_recheck as recheck  # noqa: E402


def pins(talos="v1.14.8", kubernetes="v1.37.4"):
    return f"TALOS_VERSION={talos}\nKUBERNETES_VERSION={kubernetes}\n"


class NewMinors(unittest.TestCase):
    def test_a_patch_is_not_a_new_minor(self):
        self.assertEqual(readiness.new_minors(pins(), pins(talos="v1.14.9", kubernetes="v1.37.5")), [])

    def test_each_pin_that_moves_a_line_is_listed(self):
        self.assertEqual(readiness.new_minors(pins(), pins(talos="v1.15.1", kubernetes="v1.38.0")),
                         [("TALOS_VERSION", "v1.14.8", "v1.15.1"), ("KUBERNETES_VERSION", "v1.37.4", "v1.38.0")])

    def test_minors_compare_as_numbers(self):
        self.assertEqual(len(readiness.new_minors(pins(talos="v1.9.0"), pins(talos="v1.10.0"))), 1)

    def test_a_missing_pin_is_an_error_not_no_update(self):
        with self.assertRaises(ValueError):
            readiness.new_minors(pins(), "TALOS_VERSION=v1.15.0\n")


class Age(unittest.TestCase):
    NOW = dt.datetime(2027, 1, 22, 12, tzinfo=dt.timezone.utc)

    def test_the_age_is_that_of_the_first_release_of_the_line(self):
        asked = []

        def fetch(url, headers=None):
            asked.append(url)
            return 200, json.dumps({"published_at": "2026-12-23T08:00:00Z"}).encode()

        self.assertEqual(readiness.minor_line_age("TALOS_VERSION", "v1.15.3", self.NOW, fetch), 30)
        self.assertTrue(asked[0].endswith("/siderolabs/talos/releases/tags/v1.15.0"))

    def test_an_unreadable_release_date_is_an_error(self):
        with self.assertRaises(ValueError):
            readiness.minor_line_age("TALOS_VERSION", "v1.15.0", self.NOW, lambda url, headers=None: (403, b""))


class Decide(unittest.TestCase):
    def test_a_mature_line_passes_without_scores(self):
        self.assertTrue(readiness.decide(30, None, None)[0])

    def test_a_young_line_passes_only_with_a_lower_score(self):
        self.assertTrue(readiness.decide(3, 9.8, 7.5)[0])
        self.assertFalse(readiness.decide(29, 7.5, 7.5)[0])
        self.assertFalse(readiness.decide(29, 7.5, 9.8)[0])

    def test_an_unknown_score_is_never_lower(self):
        self.assertFalse(readiness.decide(3, 9.8, None)[0])
        self.assertFalse(readiness.decide(3, None, 0.0)[0])


class Scores(unittest.TestCase):
    def test_kubernetes_is_the_worst_of_the_images_it_runs(self):
        scores = {"kube-apiserver": 7.5, "kube-controller-manager": 9.1, "kube-scheduler": 0.0, "kubelet": 5.0}
        self.assertEqual(readiness.kubernetes_score("v1.38.0", lambda image: scores[image.split("/")[-1].split(":")[0]]),
                         9.1)

    def test_one_unscanned_image_leaves_no_score(self):
        self.assertIsNone(readiness.kubernetes_score(
            "v1.38.0", lambda image: None if "scheduler" in image else 0.0))

    def test_an_sbom_trivy_read_nothing_from_is_not_clean(self):
        self.assertIsNone(readiness.sbom_score({}))
        self.assertIsNone(readiness.sbom_score({"Results": [{"Target": "talos"}]}))

    def test_an_sbom_without_findings_scores_zero(self):
        self.assertEqual(readiness.sbom_score({"Results": [{"Packages": [{"Name": "a"}]}]}), 0.0)

    def test_the_highest_cvss_in_the_sbom_counts(self):
        report = {"Results": [{"Packages": [{"Name": "a"}], "Vulnerabilities": [
            {"CVSS": {"nvd": {"V3Score": 7.2}, "ghsa": {"V3Score": 8.1}}}, {"CVSS": {"nvd": {"V2Score": 5.0}}}]}]}
        self.assertEqual(readiness.sbom_score(report), 8.1)

    def test_a_talos_advisory_counts_only_for_the_line_it_names(self):
        advisories = [{"severity": "high", "vulnerabilities": [{"vulnerable_version_range": "<1.14.9,<1.13.3"}]}]
        self.assertEqual(readiness.advisory_score("v1.14.8", advisories), 7.0)
        self.assertEqual(readiness.advisory_score("v1.14.9", advisories), 0.0)
        self.assertEqual(readiness.advisory_score("v1.15.0", advisories), 0.0)

    def test_an_advisory_states_its_own_score(self):
        advisories = [{"severity": "critical", "cvss": {"score": 9.9},
                       "vulnerabilities": [{"vulnerable_version_range": "<=1.14.8"}]}]
        self.assertEqual(readiness.advisory_score("v1.14.8", advisories), 9.9)

    def test_talos_needs_both_sources(self):
        self.assertIsNone(readiness.talos_score("v1.14.8", lambda release: 1.0, None))
        self.assertIsNone(readiness.talos_score("v1.14.8", lambda release: None, [{"severity": "low"}]))
        self.assertEqual(readiness.talos_score("v1.14.8", lambda release: 6.0, [{"severity": "low"}]), 6.0)


class Evaluate(unittest.TestCase):
    AFTER = pins(talos="v1.15.0", kubernetes="v1.38.0")

    def test_one_held_pin_holds_the_update(self):
        lines, ready, rows = readiness.evaluate(pins(), self.AFTER,
                                                lambda key, new: 40 if key == "KUBERNETES_VERSION" else 2,
                                                lambda key, release: 7.5)
        self.assertFalse(ready)
        self.assertIn("held: TALOS_VERSION", lines[0])
        self.assertIn("ready: KUBERNETES_VERSION", lines[1])

    def test_a_mature_line_is_scored_and_passes_whatever_is_found(self):
        lines, ready, rows = readiness.evaluate(pins(), self.AFTER, lambda key, new: 31,
                                                lambda key, release: 9.9)
        self.assertTrue(ready)
        self.assertEqual([row[3:5] for row in rows], [(9.9, 9.9), (9.9, 9.9)])

    def test_the_pinned_release_is_compared_with_the_proposed_one(self):
        scores = {"v1.14.8": 9.8, "v1.15.0": 7.5}
        self.assertTrue(readiness.evaluate(pins(), pins(talos="v1.15.0"), lambda key, new: 1,
                                           lambda key, release: scores[release])[1])

    def test_a_patch_passes_at_once_and_is_still_scored(self):
        lines, ready, rows = readiness.evaluate(pins(), pins(talos="v1.14.9"), None, lambda key, release: 7.5)
        self.assertTrue(ready)
        self.assertEqual([row[:5] for row in rows], [("TALOS_VERSION", "v1.14.8", "v1.14.9", 7.5, 7.5)])

    def test_a_failing_scan_does_not_hold_a_patch(self):
        def scan(key, release):
            raise OSError("network")

        lines, ready, rows = readiness.evaluate(pins(), pins(talos="v1.14.9"), None, scan)
        self.assertTrue(ready)
        self.assertEqual(rows[0][3:5], (None, None))

    def test_a_failing_scan_holds_a_young_minor(self):
        def scan(key, release):
            raise OSError("network")

        self.assertFalse(readiness.evaluate(pins(), pins(talos="v1.15.0"), lambda key, new: 1, scan)[1])

    def test_an_update_that_moves_no_pin_has_no_section(self):
        lines, ready, rows = readiness.evaluate(pins(), pins(), None, None)
        self.assertTrue(ready)
        self.assertEqual(readiness.report(rows), "")


class Report(unittest.TestCase):
    """The findings used to stay in the job log, and the pull request showed none."""

    def run_main(self, after):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / readiness.VERSIONS).parent.mkdir(parents=True)
            (root / readiness.VERSIONS).write_text(after, encoding="utf-8")
            target = root / "report.md"
            target.write_text("## heading\n", encoding="utf-8")
            with mock.patch.multiple(readiness, ROOT=root, git_show=lambda ref, path: pins(),
                                     scan_image_score=lambda: lambda image, trivy: 9.8,
                                     minor_line_age=lambda key, new, now: 9), \
                    mock.patch.dict(os.environ, {"UPGRADE_REPORT": str(target)}, clear=False), \
                    mock.patch.object(sys, "argv", ["upgrade_readiness.py", "--base", "b"]), \
                    mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": ""}), \
                    contextlib.redirect_stdout(io.StringIO()):
                code = readiness.main()
            return code, target.read_text(encoding="utf-8")

    def test_a_held_minor_shows_both_scores_on_the_pull_request(self):
        code, text = self.run_main(pins(kubernetes="v1.38.0"))
        self.assertEqual(code, 1)
        self.assertTrue(text.startswith("## heading\n"))
        self.assertIn("| `KUBERNETES_VERSION` | `v1.37.4` | 9.8 | |", text)
        self.assertIn("### Findings fixed and introduced", text)
        self.assertIn("| | `v1.38.0` | **9.8** | ❌ the minor line is 9 of 30 days old", text)

    def test_a_patch_shows_its_scores_too(self):
        code, text = self.run_main(pins(kubernetes="v1.37.5"))
        self.assertEqual(code, 0)
        self.assertIn("| | `v1.37.5` | **9.8** | ✅ no new minor line |", text)


class Recheck(unittest.TestCase):
    def pull(self, number, login="app/renovate", path=recheck.VERSIONS, draft=False):
        return {"number": number, "headRefOid": "a" * 40, "isDraft": draft, "author": {"login": login},
                "files": [{"path": path}]}

    def test_only_renovate_updates_of_the_pins_are_repeated(self):
        pulls = [self.pull(1), self.pull(2, login="someone"), self.pull(3, path="docs/x.md"),
                 self.pull(4, draft=True)]
        self.assertEqual([number for number, _ in recheck.upgrade_heads(pulls)], [1])

    def test_a_held_update_is_repeated_past_skipped_runs(self):
        runs = [{"databaseId": 1, "conclusion": "failure", "createdAt": "2027-01-01T00:00:00Z"},
                {"databaseId": 2, "conclusion": "skipped", "createdAt": "2027-01-02T00:00:00Z"}]
        self.assertEqual(recheck.run_to_repeat(runs), 1)

    def test_a_passing_or_running_gate_is_left_alone(self):
        older = {"databaseId": 1, "conclusion": "failure", "createdAt": "2027-01-01T00:00:00Z"}
        for conclusion in ("success", ""):
            newer = {"databaseId": 2, "conclusion": conclusion, "createdAt": "2027-01-02T00:00:00Z"}
            self.assertIsNone(recheck.run_to_repeat([older, newer]), conclusion)
        self.assertIsNone(recheck.run_to_repeat([]))


if __name__ == "__main__":
    unittest.main()
