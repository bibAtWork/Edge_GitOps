"""Fail-closed checks for CAO's automatic PR path: it drafts and marks ready, it never merges."""

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pr_queue
from pr_gate import validate
import pr_ready
from pr_ready import ready, safe_change
from pr_publish import agent_result, changed_files


INCIDENT = "screener-20261129T120000Z-aabbccdd"


def handoff():
    return {"schema_version": 1, "incident_id": INCIDENT, "stage": "rca",
            "status": "active", "scope": "application", "summary": "Confirmed defect",
            "root_cause_confirmed": True, "pr_candidate": True,
            "proposed_change": "Correct the reproduced parser regression in source and test it",
            "hypotheses": [{"cause": "parser regression", "evidence": "reproduced fixture",
                            "confidence": 0.97}], "recommended_checks": [],
            "report_path": f"/home/cao/reports/{INCIDENT}-rca.md"}


class PRAutomationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path(__file__).parents[6])
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.queue = self.root / "queue"
        self.handoffs = self.root / "handoffs"
        self.reports = self.root / "reports"
        self.state = self.root / "state"
        for path in (self.queue, self.handoffs, self.reports, self.state):
            path.mkdir()
        self.handoff = self.handoffs / f"{INCIDENT}-rca.json"
        self.report = self.reports / f"{INCIDENT}-rca.md"
        self.handoff.write_text(json.dumps(handoff()), encoding="utf-8")
        self.report.write_text("evidence", encoding="utf-8")

    def test_gate_requires_confirmed_cause_and_matching_scope(self):
        self.assertEqual(validate(self.handoff, self.reports)["incident_id"], INCIDENT)
        for key, value in (("root_cause_confirmed", False), ("scope", "cluster"),
                           ("pr_candidate", False)):
            bad = handoff()
            bad[key] = value
            self.handoff.write_text(json.dumps(bad), encoding="utf-8")
            with self.assertRaises(ValueError):
                validate(self.handoff, self.reports)
        self.handoff.write_text(json.dumps(handoff()), encoding="utf-8")

    def test_gate_requires_nonempty_active_status_even_for_confirmed_causes(self):
        for status in (None, "", "  ", 42, False, " Healthy ", "RESOLVED", "uncertain", "investigating"):
            with self.subTest(status=status):
                data = handoff()
                if status is None:
                    del data["status"]
                else:
                    data["status"] = status
                self.handoff.write_text(json.dumps(data), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "active problem"):
                    validate(self.handoff, self.reports)

    def test_completed_incident_selected_once_and_old_incident_ignored(self):
        completed = pr_queue.ACTIVATED_AFTER + 3600
        record = {"incident_id": INCIDENT, "state": "completed", "completed_at": completed}
        (self.queue / f"{INCIDENT}.json").write_text(json.dumps(record), encoding="utf-8")
        with patch.object(pr_queue, "QUEUE", self.queue), patch.object(
            pr_queue, "HANDOFFS", self.handoffs
        ), patch.object(pr_queue, "REPORTS", self.reports), patch.object(
            pr_queue, "STATE", self.state
        ), patch.object(pr_queue, "OUTPUT", self.root / "handoff"):
            self.assertEqual(len(list(pr_queue.candidates(completed + 60))), 1)
            with patch.object(pr_queue.time, "time", return_value=completed + 60):
                self.assertTrue(pr_queue.select())
            self.assertEqual((self.root / "handoff" / "incident-id").read_text().strip(), INCIDENT)
            self.assertEqual(json.loads((self.root / "handoff" / "rca.json").read_text())["incident_id"], INCIDENT)
            (self.state / f"{INCIDENT}.json").write_text('{"state":"no_patch"}', encoding="utf-8")
            self.assertEqual(list(pr_queue.candidates(completed + 60)), [])
            (self.state / f"{INCIDENT}.json").unlink()
            pr_queue.mark(INCIDENT, "retry", now=completed + 60)
            self.assertEqual(list(pr_queue.candidates(completed + 120)), [])
            self.assertEqual(len(list(pr_queue.candidates(completed + 3660))), 1)
            (self.state / f"{INCIDENT}.json").unlink()
            self.assertEqual(list(pr_queue.candidates(completed + 25 * 3600)), [])

    def test_ready_for_review_requires_exact_head_ci_and_small_safe_diff(self):
        record = {"repo": "bibAtWork/real-estate-screener", "number": 42,
                  "head_oid": "abc"}
        pr = {"number": 42, "state": "OPEN", "mergeable": "MERGEABLE",
              "headRefName": f"cao-sre/{INCIDENT}", "headRefOid": "abc",
              "baseRefName": "main", "statusCheckRollup": [
                  {"name": "tests / test", "status": "COMPLETED", "conclusion": "SUCCESS"},
                  {"name": "container", "status": "COMPLETED", "conclusion": "SUCCESS"}]}
        files = [{"filename": "src/parser.js", "status": "modified",
                  "additions": 4, "deletions": 2, "patch": "@@ -1 +1 @@"}]
        self.assertTrue(ready(record, handoff(), pr, files))
        self.assertFalse(ready(record, handoff(), {**pr, "headRefOid": "new"}, files))
        self.assertFalse(ready(record, handoff(), {**pr, "statusCheckRollup": []}, files))
        self.assertFalse(ready(record, handoff(), pr, [{"filename": ".github/workflows/build.yml",
                                                        "status": "modified", "additions": 1}]))
        self.assertFalse(safe_change([{"filename": "src/auth/login.js", "status": "modified",
                                       "additions": 1, "deletions": 0}]))
        self.assertFalse(safe_change([{"filename": "src/parser.js", "status": "modified",
                                       "additions": 121, "deletions": 0}]))

    def test_publisher_accepts_source_change_but_rejects_sensitive_or_deleted_files(self):
        source, clean = self.root / "source", self.root / "clean"
        for root in (source, clean):
            (root / "src").mkdir(parents=True)
            (root / "src" / "parser.js").write_text("old", encoding="utf-8")
        (source / "src" / "parser.js").write_text("fixed", encoding="utf-8")
        self.assertEqual(changed_files(source, clean, ("src/",)), ["src/parser.js"])
        (source / "src" / "auth.js").write_text("change", encoding="utf-8")
        with self.assertRaises(ValueError):
            changed_files(source, clean, ("src/",))
        (source / "src" / "auth.js").unlink()
        (source / "src" / "parser.js").unlink()
        with self.assertRaises(ValueError):
            changed_files(source, clean, ("src/",))

    def test_missing_agent_result_reports_no_passed_tests(self):
        self.assertFalse(agent_result(self.root / "missing.json")["tests_passed"])

    def test_a_passing_fix_is_marked_ready_and_never_merged(self):
        record = {"repo": pr_ready.REPO, "number": 42, "head_oid": "abc", "state": "open",
                  "incident_id": INCIDENT,
                  "handoff_sha256": hashlib.sha256(self.handoff.read_bytes()).hexdigest()}
        (self.state / f"{INCIDENT}.json").write_text(json.dumps(record), encoding="utf-8")
        pr = {"number": 42, "state": "OPEN", "isDraft": True, "mergeable": "MERGEABLE",
              "headRefName": f"cao-sre/{INCIDENT}", "headRefOid": "abc", "baseRefName": "main",
              "statusCheckRollup": [{"name": name, "status": "COMPLETED", "conclusion": "SUCCESS"}
                                    for name in ("tests / test", "container")]}
        files = [{"filename": "src/parser.js", "status": "modified", "additions": 4,
                  "deletions": 2, "patch": "@@ -1 +1 @@"}]
        calls = []

        def command(*args):
            calls.append(args)
            return json.dumps(files if args[0] == "api" else pr)

        with patch.object(pr_ready, "STATE", self.state), patch.object(pr_ready, "HANDOFFS", self.handoffs), \
                patch.object(pr_ready, "REPORTS", self.reports), patch.object(pr_ready, "command", command):
            pr_ready.reconcile()
            pr_ready.reconcile()
        self.assertEqual([args[:2] for args in calls if args[1] != "view" and args[0] != "api"], [("pr", "ready")])
        saved = json.loads((self.state / f"{INCIDENT}.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["state"], "ready")


if __name__ == "__main__":
    unittest.main()
