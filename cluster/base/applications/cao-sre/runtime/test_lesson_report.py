"""Each finished investigation is reported once, with what did not work."""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cluster-maintainer"))

import lesson_dashboard as board  # noqa: E402
import lesson_report  # noqa: E402
import lessons  # noqa: E402

RCA = "agent/infra-rca-codex/check-state"
INCIDENT = "infra-20270101T120000Z-0123abcd"
DONE = 1798806000  # 2027-01-01T12:20:00Z
FOUND = {RCA: [("2026-12-29T10:00:00Z", "Check the state first.")],
         "agent/infra-rca-codex/fresh-rule": [("2027-01-01T12:18:00Z", "New rule.")],
         "agent/infra-rca-codex/later": [("2027-01-01T13:00:00Z", "After it.")],
         "agent/screener-rca-codex/other": [("2027-01-01T12:10:00Z", "Screener.")]}
MARK = lessons.fingerprint(RCA, "Check the state first.")
DECIDED = {"approved": {MARK: RCA}, "denied": {}, "replaced": {}}


class Store:
    def __init__(self, reported=None, issue=1):
        self.noted, self.state = reported, {"issue": issue} if issue else {}

    def read(self):
        return DECIDED, self.state

    def reported(self):
        return self.noted

    def write(self, key, value):
        assert key == lesson_report.REPORTS_KEY
        self.noted = value


class ReportTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        self.github = Mock()
        self.github.read.return_value = {"id": "I1"}

    def put(self, name, value):
        path = self.home / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(value), encoding="utf-8")

    def investigation(self, incident=INCIDENT, state="completed", **record):
        self.put(f"crew-queue/{incident}.json", {"state": state, "completed_at": DONE, **record})
        for stem in (incident, f"{incident}-rca"):
            self.put(f"handoffs/{stem}.validation.json", {"status": "validated"})
        self.put(f"lesson-snapshots/{incident}.rca.json", [MARK])
        self.put(f"lesson-snapshots/{incident}.retrospect.json", [MARK])

    def announce(self, store):
        return lesson_report.announce(self.github, store, self.home, FOUND)

    def comment(self):
        return self.github.comment.call_args.args[1]

    def handoff(self, **fields):
        self.put(f"handoffs/{INCIDENT}-rca.json", {
            "summary": "The job failed.", "hypotheses": [{"cause": "Rate limit"}],
            "recommended_checks": ["Read the job"], **fields})

    def test_the_finding_is_quoted_so_that_nothing_in_it_renders(self):
        self.investigation()
        self.handoff(summary="``` @someone ![x](https://example.org/?q=1) password=hunter2",
                     recommended_checks=["a", "b", "c", "d"])
        self.announce(Store(reported=[]))
        text = self.comment()
        block = text.split("```text\n", 1)[1].split("\n```", 1)[0]
        self.assertEqual(text.count("```"), 2)
        self.assertIn("@someone", block)
        self.assertIn("password=[REDACTED]", block)
        self.assertNotIn("hunter2", text)
        self.assertIn("Likely cause: Rate limit", block)
        self.assertIn("Check: c", block)
        self.assertNotIn("Check: d", block)

    def test_an_unvalidated_finding_is_not_shown(self):
        self.investigation()
        self.handoff()
        self.put(f"handoffs/{INCIDENT}-rca.validation.json", {"status": "failed"})
        self.announce(Store(reported=[]))
        self.assertNotIn("investigator found", self.comment())

    def test_a_clean_investigation_is_reported_once(self):
        self.investigation()
        store = Store(reported=[])
        self.assertEqual(self.announce(store), "reported 1 investigations")
        text = self.comment()
        for line in ("Approved lessons given to the root-cause step: 1", "Cause confirmed: no",
                     "Retrospective started: yes", "Lessons written while it ran: fresh rule\n",
                     "worked from start to finish"):
            self.assertIn(line, text)
        self.assertNotIn("Check this", text)
        self.assertEqual(self.announce(store), "no newly finished investigation")
        self.assertEqual(self.github.comment.call_count, 1)

    def test_what_did_not_work_is_named(self):
        self.investigation()
        (self.home / f"lesson-snapshots/{INCIDENT}.retrospect.json").unlink()
        self.put(f"lesson-snapshots/{INCIDENT}.rca.json", [])
        self.put(f"handoffs/{INCIDENT}-rca.validation.json", {"status": "failed"})
        self.put(f"crew-queue/{INCIDENT}.json",
                 {"state": "needs_review", "reason": "rca:missing_handoff <!-- x -->"})
        self.announce(Store(reported=[]))
        text = self.comment()
        for line in ("needs review: rca missing_handoff", "although 1 are approved",
                     "did not both pass validation", "retrospective did not run"):
            self.assertIn(line, text)
        self.assertNotIn("<!--", text)
        self.assertNotIn("start to finish", text)

    def test_a_step_that_never_got_the_lessons_is_named(self):
        self.investigation()
        (self.home / f"lesson-snapshots/{INCIDENT}.rca.json").unlink()
        self.announce(Store(reported=[]))
        self.assertIn("never given the lessons", self.comment())

    def test_the_first_run_only_notes_what_is_already_over(self):
        self.investigation()
        self.put("crew-queue/infra-20270102T000000Z-0123abcd.json", {"state": "running"})
        store = Store()
        self.assertEqual(self.announce(store), "noted 1 earlier investigations")
        self.assertEqual(store.noted, [INCIDENT])
        self.github.comment.assert_not_called()

    def test_running_foreign_and_damaged_records_are_not_reported(self):
        self.put(f"crew-queue/{INCIDENT}.json", {"state": "running"})
        self.put("crew-queue/notes.json", {"state": "completed"})
        self.put("crew-queue/infra-20270101T130000Z-0123abcd.json", ["completed"])
        self.assertEqual(self.announce(Store(reported=[])), "no newly finished investigation")

    def test_a_burst_is_split_and_nothing_is_marked_before_it_was_told(self):
        many = [f"infra-20270101T12{number:02d}00Z-0123abcd" for number in range(12)]
        for incident in many:
            self.investigation(incident)
        store = Store(reported=["infra-20260101T000000Z-0123abcd"])
        self.announce(store)
        self.assertEqual(store.noted, many[:10])
        self.announce(store)
        self.assertEqual(store.noted, many)
        self.github.comment.side_effect = RuntimeError
        self.investigation("infra-20270101T130000Z-0123abcd")
        with self.assertRaises(RuntimeError):
            self.announce(store)
        self.assertEqual(store.noted, many)

    def test_nothing_is_said_before_there_is_an_issue(self):
        self.investigation()
        store = Store(reported=[], issue=None)
        self.assertIn("no issue", self.announce(store))
        self.assertEqual(store.noted, [])

    def test_the_dashboard_job_reports_after_updating_the_issue(self):
        order = []
        with patch.object(board, "run", side_effect=lambda *a, **k: order.append("run")), \
                patch.object(board.lesson_report, "announce",
                             side_effect=lambda *a: order.append("announce")), \
                patch.object(lessons, "stored", return_value=FOUND):
            board.main([], Store(), Mock(return_value=(self.github, "app")))
        self.assertEqual(order, ["run", "announce"])


if __name__ == "__main__":
    unittest.main()
